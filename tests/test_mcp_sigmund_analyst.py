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
import functools
import json
import os
import sys
import threading
from unittest.mock import MagicMock

import pytest
from qtpy.QtCore import QEvent, QTimer
from qtpy.QtGui import QTextCursor
from qtpy.QtWidgets import QApplication, QDialogButtonBox

from pyqt_code_editor import settings
from pyqt_code_editor.components.editor_panel import EditorPanel
from pyqt_code_editor.components.sigmund_mcp_relay import sigmund_mcp_relay_widget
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


def _run_session(editor_panel, qapp, policy):
    """Start a real MCP client/server pair over in-memory streams and return
    (client session wrapper, server loop, done flag, thread). The server is
    built for ``policy``.
    """
    import anyio
    from mcp.client.session import ClientSession

    server = mcp_sigmund_analyst.make_mcp(editor_panel)(policy)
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
    return _PumpedSession(holder['session'], holder['loop'], qapp), holder, thread


def _stop_session(session, holder, thread, qapp):
    # Shut the session down *before* the panel is touched again, so that
    # nothing on the background thread can reach a Qt object afterwards.
    holder['loop'].call_soon_threadsafe(holder['done'].set)
    thread.join(timeout=5)
    assert not thread.is_alive(), 'MCP background thread did not shut down'
    qapp.processEvents()


@pytest.fixture
def mcp_session(clean_panel, qapp):
    """An MCP client session connected to a server with the default policy
    (confirm). See ``policy_session`` for a specific policy.
    """
    session, holder, thread = _run_session(clean_panel, qapp,
                                           mcp_sigmund_analyst.EXECUTION_CONFIRM)
    yield session
    _stop_session(session, holder, thread, qapp)


@pytest.fixture
def policy_session(qapp, tmp_path):
    """Build a session for a given execution policy::

        session, fake_console = policy_session('allow')

    Each session gets its own EditorPanel, because the test fakes the
    panel's ``window()`` (to stand in for the main window that owns the
    Jupyter console) and that replacement must not leak into other tests.
    The Jupyter console is a MagicMock, so execute_python can be observed
    without a kernel. Like the real console, it emits ``execution_complete``
    *after* ``execute_code`` has returned (through a zero-delay timer): the
    server connects the signal and only then starts waiting, so a signal
    emitted synchronously would arrive before anyone is listening, and the
    server would wait for its 5-minute timeout.

    ``console.execution_results`` maps code to the ``(output, result)`` that
    its execution emits; code that is not in it emits ``('ran: <code>', {})``
    (text only, like a console without rich output).
    """
    created = []

    def build(policy):
        panel = EditorPanel()
        panel.show()
        qapp.processEvents()
        console = MagicMock()
        console.execution_complete = _FakeSignal()
        console.execution_results = {}
        # The kernel-management API of the Jupyter console (see
        # JupyterConsole): the server reads these, so they must not be
        # auto-generated MagicMock attributes.
        console.kernel_names = ['heymans', 'python3']
        console.list_python_kernels = lambda: list(console.kernel_names)
        console.active_kernel_info = lambda: _ACTIVE_KERNEL_INFO.copy()
        console.add_console_tab = MagicMock(side_effect=_fake_tab)
        console.add_prepared_kernel = MagicMock(side_effect=_fake_tab)
        console.prepare_kernel_off_thread = MagicMock(
            side_effect=_prepare_one_off)

        def execute_code(code):
            # A partial() is a real, bound callable; PyQt rejects the result
            # of an unbound ``MagicMock.emit`` lookup (which is None) as a
            # slot. The timer fires once the server's local event loop runs.
            output, result = console.execution_results.get(
                code, (f'ran: {code}', {}))
            QTimer.singleShot(
                0, functools.partial(console.execution_complete.emit,
                                     output, result))

        console.execute_code.side_effect = execute_code
        app = _FakeApp(console)
        panel.window = lambda: app
        session, holder, thread = _run_session(panel, qapp, policy)
        created.append((session, holder, thread, panel))
        console._app = app
        return session, console

    yield build
    for session, holder, thread, panel in created:
        _stop_session(session, holder, thread, qapp)
        for tab_widget in panel.central_splitter.tab_widgets():
            for editor in tab_widget.editors():
                editor.set_modified(False)
            tab_widget.close_all_tabs()
        panel.close()
        panel.deleteLater()
    qapp.processEvents()
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


class _FakeSignal:
    """Just enough of a Qt signal for the bridge: connect/emit/disconnect."""

    def __init__(self):
        self._slots = []

    def connect(self, slot):
        self._slots.append(slot)

    def disconnect(self, slot):
        self._slots.remove(slot)

    def emit(self, *args):
        for slot in list(self._slots):
            slot(*args)


_ACTIVE_KERNEL_INFO = {
    'name': 'heymans', 'display_name': 'Heymans Lab',
    'python_executable': '/venv/bin/python', 'language': 'python',
    'kernel_pid': 4242, 'tab_title': 'Heymans Lab', 'tab_index': 0,
    'tab_count': 2, 'other_kernels': ['python3'],
}

_PREPARED_ONE_OFF = {
    'ok': True, 'python_executable': '/venv/bin/python', 'name': None,
    'kernel_name': 'sigmund-one-off', 'display_name': 'venv',
    'kernel_spec_manager': object(), 'temporary_spec_dir': '/tmp/spec',
}


class _FakeTab:
    """What JupyterConsole.add_console_tab returns: the server reads the
    kernel name and the interpreter for its reply.
    """

    def __init__(self, kernel_name, **kwargs):
        self.kernel_name = kernel_name
        self.python_executable = kwargs.get('python_executable',
                                            '/venv/bin/python')


def _fake_tab(kernel_name, **kwargs):
    return _FakeTab(kernel_name, **kwargs)


def _prepare_one_off(path, name=None):
    assert name is None, 'the MCP tool never remembers an executable'
    result = dict(_PREPARED_ONE_OFF)
    result['python_executable'] = path
    return result


class _FakeApp:
    """Stands in for the main window that owns the Jupyter console."""

    def __init__(self, console):
        self._jupyter_console = console
        self.shown = []

    def _toggle_dock_widget(self, widget, show=None):
        self.shown.append((widget, show))


class _NoSleep:
    """Replaces ``time`` in the server module during tests: the half-second
    pause before executing Python code only slows the tests down."""

    @staticmethod
    def sleep(_seconds):
        pass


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
    return _structured(session, 'get_editor_state')


def _structured(session, name, arguments=None):
    """The structured result of a tool call: the SDK's structured content
    when there is any (a tool declared ``-> list[str]`` wraps it as
    ``{'result': [...]}``), else the JSON of its text block.
    """
    result = session.call_tool(name, arguments or {})
    structured = getattr(result, 'structured_content', None)
    if structured is not None:
        if set(structured) == {'result'}:
            return structured['result']
        return structured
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
            'execute_python', 'execute_shell',
            'list_available_python_kernels', 'start_python_kernel',
            'active_python_kernel'} <= set(tools)
    assert tools['get_editor_state'].annotations.read_only_hint is True
    assert tools['reveal_range'].annotations.read_only_hint is False
    # The kernel tools: listing and inspecting are read-only, starting is not
    assert tools['list_available_python_kernels'].annotations.read_only_hint is True
    assert tools['active_python_kernel'].annotations.read_only_hint is True
    assert tools['start_python_kernel'].annotations.read_only_hint is False
    assert tools['start_python_kernel'].annotations.idempotent_hint is False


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
# Code execution policy
# ----------------------------------------------------------------------
@pytest.mark.parametrize('policy', mcp_sigmund_analyst.EXECUTION_POLICIES)
def test_policy_is_stated_in_tool_description(policy_session, policy):
    """The agent learns the policy from the tool description, before it runs
    anything."""
    session, _ = policy_session(policy)
    tools = {t.name: t for t in session.list_tools().tools}
    note = {
        'disabled': 'DISABLED',
        'confirm': 'approve every command',
        'allow': 'even in unsafe mode',
    }[policy]
    for name in ('execute_python', 'execute_shell'):
        assert note in (tools[name].description or ''), (name, policy)


@pytest.mark.parametrize('code_tool', ['execute_python', 'execute_shell'])
def test_policy_disabled_refuses_without_touching_the_system(
        policy_session, code_tool, monkeypatch):
    session, console = policy_session('disabled')
    text = _text(session.call_tool(code_tool, {'code': 'print(1)'}))
    assert text == mcp_sigmund_analyst.EXECUTION_REFUSED
    # Nothing was executed: no kernel was touched ...
    console.execute_code.assert_not_called()
    # ... and no shell command was run.
    fake_run = MagicMock(side_effect=AssertionError('the shell was used'))
    monkeypatch.setattr(mcp_sigmund_analyst.subprocess, 'run', fake_run)
    session.call_tool(code_tool, {'code': 'echo hi'})
    fake_run.assert_not_called()


def test_policy_confirm_asks_and_runs_when_approved(policy_session, monkeypatch):
    session, console = policy_session('confirm')
    asked = []

    def fake_confirm(self, code, language, assessment=None,
                     working_directory=None):
        asked.append((code, language))
        return True

    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm', fake_confirm)
    # The half-second pause before executing is pointless in a test.
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    text = _text(session.call_tool('execute_python', {'code': 'print(1)'}))
    assert asked == [('print(1)', 'python')]
    console.execute_code.assert_called_once_with('print(1)')
    assert '<output>\nran: print(1)\n</output>' in text


def test_policy_confirm_declined_command_is_cancelled(policy_session, monkeypatch):
    session, console = policy_session('confirm')
    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm',
                        lambda self, code, language, *args, **kwargs: False)
    text = _text(session.call_tool('execute_python', {'code': 'print(1)'}))
    # A declined command is not the same as execution being disabled
    assert text == mcp_sigmund_analyst.ACTION_CANCELLED
    console.execute_code.assert_not_called()


def test_policy_allow_runs_without_asking(policy_session, monkeypatch):
    session, console = policy_session('allow')
    monkeypatch.setattr(
        mcp_sigmund_analyst._GuiBridge, '_run_confirm',
        lambda self, code, language, *args, **kwargs: pytest.fail('confirmation dialog was shown'))
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    text = _text(session.call_tool('execute_python', {'code': 'print(1)'}))
    console.execute_code.assert_called_once_with('print(1)')
    assert '<output>\nran: print(1)\n</output>' in text


def test_policy_allow_runs_shell_without_asking(policy_session):
    session, _ = policy_session('allow')
    text = _text(session.call_tool('execute_shell', {'code': 'echo policy-ok'}))
    assert 'policy-ok' in text


def test_policy_confirm_shell_declined(policy_session, monkeypatch):
    session, _ = policy_session('confirm')
    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm',
                        lambda self, code, language, *args, **kwargs: False)
    text = _text(session.call_tool('execute_shell', {'code': 'echo should-not-run'}))
    assert text == mcp_sigmund_analyst.ACTION_CANCELLED


def test_editor_tools_ignore_the_policy(policy_session, tmp_path):
    """Disabling code execution must not disable the editor tools."""
    session, _ = policy_session('disabled')
    path = _write(tmp_path, 'foo.py', 'a = 1\n')
    text = _text(session.call_tool('open_file', {'path': path}))
    assert text == f'Opened {path}'
    assert _state(session)['active_file'] == path


# ----------------------------------------------------------------------
# Mandatory risk gate under EXECUTION_ALLOW
# ----------------------------------------------------------------------
def test_allow_risk_gate_declined_python_executes_nothing(
        policy_session, monkeypatch):
    session, console = policy_session('allow')
    asked = []

    def fake_confirm(self, code, language, assessment=None,
                     working_directory=None):
        asked.append((code, language, assessment, working_directory))
        return False

    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm', fake_confirm)
    text = _text(session.call_tool('execute_python', {
        'code': 'import shutil\nshutil.rmtree("/tmp/example")'}))
    assert text == mcp_sigmund_analyst.ACTION_CANCELLED
    console.execute_code.assert_not_called()
    assert len(asked) == 1
    assert asked[0][2].requires_confirmation
    assert asked[0][2].findings


def test_allow_risk_gate_approved_python_executes_once(
        policy_session, monkeypatch):
    session, console = policy_session('allow')
    monkeypatch.setattr(
        mcp_sigmund_analyst._GuiBridge, '_run_confirm',
        lambda self, code, language, *args, **kwargs: True)
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    code = 'import os\nos.remove("example")'
    session.call_tool('execute_python', {'code': code})
    console.execute_code.assert_called_once_with(code)


def test_allow_risk_gate_declined_shell_executes_nothing(
        policy_session, monkeypatch):
    session, _ = policy_session('allow')
    asked = []

    def fake_confirm(self, code, language, assessment=None,
                     working_directory=None):
        asked.append(assessment)
        return False

    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm', fake_confirm)
    fake_run = MagicMock(side_effect=AssertionError('the shell was used'))
    monkeypatch.setattr(mcp_sigmund_analyst.subprocess, 'run', fake_run)
    text = _text(session.call_tool(
        'execute_shell', {'code': 'rm -rf /tmp/example'}))
    assert text == mcp_sigmund_analyst.ACTION_CANCELLED
    fake_run.assert_not_called()
    assert asked and asked[0].findings


def test_allow_uncertain_shell_requires_confirmation(policy_session, monkeypatch):
    session, _ = policy_session('allow')
    asked = []

    def fake_confirm(self, code, language, assessment=None,
                     working_directory=None):
        asked.append(assessment)
        return False

    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm', fake_confirm)
    text = _text(session.call_tool('execute_shell', {'code': 'echo $HOME'}))
    assert text == mcp_sigmund_analyst.ACTION_CANCELLED
    assert asked and asked[0].uncertain


def test_allow_analyzer_exception_fails_closed(policy_session, monkeypatch):
    session, console = policy_session('allow')
    asked = []

    def broken(_code, _language):
        raise RuntimeError('analyzer unavailable')

    def fake_confirm(self, code, language, assessment=None,
                     working_directory=None):
        asked.append(assessment)
        return False

    monkeypatch.setattr(mcp_sigmund_analyst, 'assess_code', broken)
    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm', fake_confirm)
    text = _text(session.call_tool('execute_python', {'code': 'print(1)'}))
    assert text == mcp_sigmund_analyst.ACTION_CANCELLED
    console.execute_code.assert_not_called()
    assert asked and asked[0].uncertain


def test_allow_unsafe_auto_accepts_ordinary_risk(policy_session, monkeypatch):
    monkeypatch.setattr(settings, 'sigmund_mcp_relay_unsafe', True)
    session, console = policy_session('allow')
    monkeypatch.setattr(
        mcp_sigmund_analyst._GuiBridge, '_run_confirm',
        lambda *args, **kwargs: pytest.fail('ordinary risk prompted in unsafe mode'))
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    code = 'import os\nos.remove("example")'
    session.call_tool('execute_python', {'code': code})
    console.execute_code.assert_called_once_with(code)


def test_allow_unsafe_auto_accepts_uncertain_code(policy_session, monkeypatch):
    monkeypatch.setattr(settings, 'sigmund_mcp_relay_unsafe', True)
    session, _ = policy_session('allow')
    monkeypatch.setattr(
        mcp_sigmund_analyst._GuiBridge, '_run_confirm',
        lambda *args, **kwargs: pytest.fail('uncertain code prompted in unsafe mode'))
    text = _text(session.call_tool('execute_shell', {'code': 'echo $HOME'}))
    assert 'executed' in text


def test_allow_unsafe_still_confirms_high_risk_recursive_delete(
        policy_session, monkeypatch):
    monkeypatch.setattr(settings, 'sigmund_mcp_relay_unsafe', True)
    session, _ = policy_session('allow')
    asked = []

    def fake_confirm(self, code, language, assessment=None,
                     working_directory=None):
        asked.append(assessment)
        return False

    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm', fake_confirm)
    fake_run = MagicMock(side_effect=AssertionError('the shell was used'))
    monkeypatch.setattr(mcp_sigmund_analyst.subprocess, 'run', fake_run)
    text = _text(session.call_tool(
        'execute_shell', {'code': 'rm -rf /tmp/example'}))
    assert text == mcp_sigmund_analyst.ACTION_CANCELLED
    fake_run.assert_not_called()
    assert len(asked) == 1
    assert asked[0].high_risk
    assert asked[0].requires_confirmation


def test_confirmation_dialog_shows_risks_and_working_directory(qapp, tmp_path):
    from qtpy.QtWidgets import QLabel
    from pyqt_code_editor.components.sigmund_mcp_relay.confirm_run_code_dialog \
        import ConfirmRunCodeDialog
    from pyqt_code_editor.components.sigmund_mcp_relay.execution_risk \
        import assess_python

    code = 'import shutil\nshutil.rmtree("x")'
    dialog = ConfirmRunCodeDialog(
        None, code, 'python', assessment=assess_python(code),
        working_directory=str(tmp_path))
    try:
        labels = [label.text() for label in dialog.findChildren(QLabel)]
        assert any('Detected risks:' in text for text in labels)
        assert any(str(tmp_path) in text for text in labels)
    finally:
        dialog.close()


# ----------------------------------------------------------------------
# Figures: the rich output of execute_python
# ----------------------------------------------------------------------
_PNG = ('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk'
        'YPhfDwAChwGA60e6kgAAAABJRU5ErkJggg==')  # a 1x1 pixel PNG
_SVG = '<svg xmlns="http://www.w3.org/2000/svg"/>'


def _figure_result(*data_dicts):
    """What the console reports for code that drew figures: the parts of the
    console's ``execution_complete`` result, as JupyterConsoleTab builds
    them, for a stream message followed by one ``display_data`` per figure.
    """
    parts = [{'msg_type': 'stream', 'name': 'stdout', 'text': 'a figure'}]
    for data in data_dicts:
        parts.append({'msg_type': 'display_data', 'data': data,
                      'metadata': {}})
    return {'parts': parts, 'msg_id': 'fake-msg-id'}


def _images(result):
    """The (mimeType, data) of the image blocks of a tool result."""
    return [(block.mime_type, block.data) for block in result.content
            if getattr(block, 'type', None) == 'image']


def test_execute_python_returns_figures_as_images(policy_session, monkeypatch):
    """A figure drawn with the inline backend reaches the agent as an image
    block, after the text; a figure that comes in several mimetypes is
    sent once, as PNG.
    """
    session, console = policy_session('allow')
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    console.execution_results['plot'] = (
        'a figure\n<Figure size 640x480 with 1 Axes>',
        _figure_result({'text/plain': '<Figure size 640x480 with 1 Axes>',
                        'image/png': _PNG, 'image/svg+xml': _SVG},
                       {'image/png': _PNG * 2}))
    result = session.call_tool('execute_python', {'code': 'plot'})
    console.execute_code.assert_called_once_with('plot')
    text = _text(result)
    assert '<output>\na figure\n<Figure size 640x480 with 1 Axes>\n</output>' in text
    # The text comes first, then one image per figure; PNG wins over SVG
    assert [b.type for b in result.content] == ['text', 'image', 'image']
    assert _images(result) == [('image/png', _PNG), ('image/png', _PNG * 2)]


def test_execute_python_without_figures_returns_text_only(policy_session, monkeypatch):
    """Code that draws nothing gives a single text block, as before."""
    session, _ = policy_session('allow')
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    result = session.call_tool('execute_python', {'code': 'print(1)'})
    assert [b.type for b in result.content] == ['text']
    assert '<output>\nran: print(1)\n</output>' in _text(result)


def test_execute_python_svg_only_figure(policy_session, monkeypatch):
    """A figure that only comes as SVG is returned as SVG."""
    session, console = policy_session('allow')
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    console.execution_results['plot'] = (
        '', _figure_result({'image/svg+xml': _SVG}))
    assert _images(session.call_tool('execute_python', {'code': 'plot'})) == \
        [('image/svg+xml', _SVG)]


def test_execute_python_figure_limits(policy_session, monkeypatch):
    """Figures beyond MAX_IMAGES, or above the size limit, are replaced by a
    note rather than sent.
    """
    session, console = policy_session('allow')
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    too_big = 'A' * (mcp_sigmund_analyst.MAX_IMAGE_BASE64_CHARS + 1)
    data = [{'image/png': too_big}] + \
        [{'image/png': _PNG}] * mcp_sigmund_analyst.MAX_IMAGES + \
        [{'image/png': _PNG}] * 2  # two beyond the limit
    console.execution_results['plot'] = ('', _figure_result(*data))
    result = session.call_tool('execute_python', {'code': 'plot'})
    texts = [block.text for block in result.content if block.type == 'text']
    assert len(_images(result)) == mcp_sigmund_analyst.MAX_IMAGES
    assert texts[1] == '[Figure 1 is not shown: it is too large to return]'
    # Figure 1 was skipped, so figures 2 .. MAX_IMAGES+1 were sent; the next
    # one is the first beyond the limit, with one more after it
    assert texts[-1] == (
        f'[Figure {mcp_sigmund_analyst.MAX_IMAGES + 2} and 1 more are not '
        f'shown: at most {mcp_sigmund_analyst.MAX_IMAGES} figures are returned '
        'per call]')


def test_execute_python_single_figure_beyond_the_limit(policy_session, monkeypatch):
    """Exactly one figure beyond the limit gets a note about that one figure
    only (no 'and 0 more').
    """
    session, console = policy_session('allow')
    monkeypatch.setattr(mcp_sigmund_analyst, 'time', _NoSleep)
    data = [{'image/png': _PNG}] * (mcp_sigmund_analyst.MAX_IMAGES + 1)
    console.execution_results['plot'] = ('', _figure_result(*data))
    texts = [block.text for block in
             session.call_tool('execute_python', {'code': 'plot'}).content
             if block.type == 'text']
    assert texts[-1] == (
        f'[Figure {mcp_sigmund_analyst.MAX_IMAGES + 1} is not shown: at most '
        f'{mcp_sigmund_analyst.MAX_IMAGES} figures are returned per call]')


def test_execute_python_refusal_is_a_text_block(policy_session):
    """A refused command is a text-only result, not an error."""
    session, console = policy_session('disabled')
    result = session.call_tool('execute_python', {'code': 'print(1)'})
    assert [b.type for b in result.content] == ['text']
    assert _text(result) == mcp_sigmund_analyst.EXECUTION_REFUSED
    console.execute_code.assert_not_called()


def test_python_result_picks_images_in_order_of_preference():
    """The pure helper behind the tool: one image per part, in the order of
    IMAGE_MIME_TYPES, and nothing for parts without image data.
    """
    result = {'parts': [
        {'msg_type': 'stream', 'text': 'hello'},
        {'data': {'text/plain': 'x', 'image/jpeg': 'J'}},
        {'data': {'image/svg+xml': 'S'}},
        {'data': {'image/png': 'P'}},
    ]}
    assert mcp_sigmund_analyst._python_result('1', 'hello', result)['images'] == [
        {'mime_type': 'image/jpeg', 'data': 'J'},
        {'mime_type': 'image/svg+xml', 'data': 'S'},
        {'mime_type': 'image/png', 'data': 'P'},
    ]
    # A console without rich output (no parts, or no result at all)
    assert mcp_sigmund_analyst._python_result('1', 'hello', {})['images'] == []
    assert mcp_sigmund_analyst._python_result('1', 'hello')['images'] == []


# ----------------------------------------------------------------------
# The policy picker
# ----------------------------------------------------------------------
def test_policy_dialog_defaults_to_confirm(qapp):
    dialog = sigmund_mcp_relay_widget.ExecutionPolicyDialog()
    ok = dialog._buttons.button(QDialogButtonBox.Ok)
    dialog.show()
    qapp.processEvents()
    try:
        assert dialog.policy() == 'confirm'
        assert ok.isEnabled()
        assert not dialog._ack.isVisible()
    finally:
        dialog.close()


def test_policy_dialog_requires_acknowledgement_for_unconfirmed(qapp):
    dialog = sigmund_mcp_relay_widget.ExecutionPolicyDialog(current='confirm')
    ok = dialog._buttons.button(QDialogButtonBox.Ok)
    dialog.show()
    try:
        dialog._radios['allow'].setChecked(True)
        qapp.processEvents()
        assert dialog.policy() == 'allow'
        # Not acknowledged yet: the unsafe choice cannot be accepted
        assert not ok.isEnabled()
        assert dialog._ack.isVisible()
        dialog._ack.setChecked(True)
        assert ok.isEnabled()
        # Switching away removes the requirement again
        dialog._radios['disabled'].setChecked(True)
        qapp.processEvents()
        assert ok.isEnabled()
        assert not dialog._ack.isVisible()
    finally:
        dialog.close()


def test_policy_dialog_preselects_the_current_policy(qapp):
    for policy in mcp_sigmund_analyst.EXECUTION_POLICIES:
        dialog = sigmund_mcp_relay_widget.ExecutionPolicyDialog(current=policy)
        try:
            assert dialog.policy() == policy
        finally:
            dialog.close()


def test_pick_execution_policy_cancel_returns_none(monkeypatch):
    """Cancelling leaves the server unconfigured (None), whatever is selected."""
    monkeypatch.setattr(sigmund_mcp_relay_widget.ExecutionPolicyDialog, 'exec',
                        lambda self: sigmund_mcp_relay_widget.QDialog.Rejected)
    assert sigmund_mcp_relay_widget.pick_execution_policy('allow') is None


def test_pick_execution_policy_returns_the_choice(monkeypatch):
    monkeypatch.setattr(sigmund_mcp_relay_widget.ExecutionPolicyDialog, 'exec',
                        lambda self: sigmund_mcp_relay_widget.QDialog.Accepted)
    monkeypatch.setattr(sigmund_mcp_relay_widget.ExecutionPolicyDialog, 'policy',
                        lambda self: 'disabled')
    assert sigmund_mcp_relay_widget.pick_execution_policy() == 'disabled'


def test_old_review_setting_is_gone():
    """The policy replaces the old confirm checkbox; the two must not coexist."""
    assert not hasattr(settings, 'sigmund_mcp_relay_review_actions')


# ----------------------------------------------------------------------
# Kernel tools
# ----------------------------------------------------------------------
def _kernel_session(policy_session, policy='allow'):
    session, console = policy_session(policy)
    return session, console


def test_list_available_python_kernels(policy_session):
    session, console = _kernel_session(policy_session)
    # The fake console resolves targets through its ``available_kernels`` (a
    # MagicMock attribute) and refreshes the menu; the server only reads the
    # list that the console reports.
    console.refresh_kernel_menu = lambda: list(console.kernel_names)
    console.available_kernels = {
        name: {'spec': {'display_name': name, 'language': 'python',
                        'argv': ['/x/python']}}
        for name in console.kernel_names}
    assert _structured(session, 'list_available_python_kernels') == \
        ['heymans', 'python3']


def test_active_python_kernel(policy_session):
    session, _ = _kernel_session(policy_session)
    assert _structured(session, 'active_python_kernel') == _ACTIVE_KERNEL_INFO


def test_start_python_kernel_by_name(policy_session):
    session, console = _kernel_session(policy_session)
    console.refresh_kernel_menu = lambda: list(console.kernel_names)
    console.available_kernels = {
        name: {'spec': {'display_name': name, 'language': 'python',
                        'argv': ['/x/python']}}
        for name in console.kernel_names}
    text = _text(session.call_tool(
        'start_python_kernel', {'name_or_python_executable': 'heymans'}))
    console.add_console_tab.assert_called_once_with('heymans')
    console.prepare_kernel_off_thread.assert_not_called()
    assert text.startswith("Started kernel 'heymans'")
    # The console dock is shown so that the user sees the new tab
    assert console.add_console_tab.call_count == 1


def test_start_python_kernel_by_executable_is_not_remembered(policy_session):
    session, console = _kernel_session(policy_session)
    console.refresh_kernel_menu = lambda: list(console.kernel_names)
    console.available_kernels = {}
    exe = sys.executable
    text = _text(session.call_tool(
        'start_python_kernel', {'name_or_python_executable': exe}))
    # Prepared off the GUI thread, then added on it; never remembered
    console.prepare_kernel_off_thread.assert_called_once_with(exe)
    console.add_prepared_kernel.assert_called_once()
    (result,), _ = console.add_prepared_kernel.call_args
    assert result['name'] is None
    assert result['python_executable'] == exe
    console.add_console_tab.assert_not_called()
    assert 'not remembered' in text


def test_start_python_kernel_unknown_target(policy_session):
    session, console = _kernel_session(policy_session)
    console.refresh_kernel_menu = lambda: list(console.kernel_names)
    console.available_kernels = {}
    text = _text(session.call_tool(
        'start_python_kernel', {'name_or_python_executable': 'no-such-kernel-xyz'}))
    assert text.startswith('No Python kernel or executable found for')
    assert 'heymans, python3' in text
    console.add_console_tab.assert_not_called()
    console.prepare_kernel_off_thread.assert_not_called()


def test_start_python_kernel_without_a_target(policy_session):
    session, console = _kernel_session(policy_session)
    text = _text(session.call_tool('start_python_kernel',
                                   {'name_or_python_executable': '  '}))
    assert text == 'No kernel name or Python executable given.'
    console.add_console_tab.assert_not_called()


def test_start_python_kernel_reports_a_failing_preparation(policy_session):
    session, console = _kernel_session(policy_session)
    console.refresh_kernel_menu = lambda: list(console.kernel_names)
    console.available_kernels = {}
    console.prepare_kernel_off_thread = MagicMock(
        side_effect=mcp_sigmund_analyst.kernel_installer.KernelSetupError(
            'ipykernel could not be installed'))
    text = _text(session.call_tool(
        'start_python_kernel', {'name_or_python_executable': sys.executable}))
    assert text.startswith('Could not start kernel from')
    assert 'ipykernel could not be installed' in text
    console.add_prepared_kernel.assert_not_called()


def test_start_python_kernel_without_a_console(policy_session):
    session, console = _kernel_session(policy_session)
    console.refresh_kernel_menu = lambda: list(console.kernel_names)
    console.available_kernels = {}
    # A main window without a Jupyter console
    app = console._app
    app._jupyter_console = None
    try:
        text = _text(session.call_tool(
            'start_python_kernel', {'name_or_python_executable': 'heymans'}))
    finally:
        app._jupyter_console = console
    assert text == 'Kernels cannot be started: no Jupyter console was found.'
    console.add_console_tab.assert_not_called()


# ----------------------------------------------------------------------
# The kernel tools and the execution policy
# ----------------------------------------------------------------------
def test_kernel_start_is_refused_when_execution_is_disabled(policy_session):
    """Starting a kernel implies running code in it, so the tool goes through
    the same gate as code execution."""
    session, console = _kernel_session(policy_session, 'disabled')
    text = _text(session.call_tool(
        'start_python_kernel', {'name_or_python_executable': 'heymans'}))
    assert text == mcp_sigmund_analyst.EXECUTION_REFUSED
    console.add_console_tab.assert_not_called()
    console.prepare_kernel_off_thread.assert_not_called()
    # Listing and inspecting are read-only and remain available
    assert _structured(session, 'list_available_python_kernels')
    assert _structured(session, 'active_python_kernel')


@pytest.mark.parametrize('target', ['heymans', '/venv/bin/python'])
def test_kernel_start_asks_for_confirmation(policy_session, monkeypatch, target):
    session, console = _kernel_session(policy_session, 'confirm')
    console.refresh_kernel_menu = lambda: list(console.kernel_names)
    console.available_kernels = {
        name: {'spec': {'display_name': name, 'language': 'python',
                        'argv': ['/x/python']}}
        for name in console.kernel_names}
    asked = []

    def fake_confirm(self, code, language, assessment=None,
                     working_directory=None):
        asked.append((code, language))
        return True

    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm', fake_confirm)
    session.call_tool('start_python_kernel', {'name_or_python_executable': target})
    assert len(asked) == 1
    assert target in asked[0][0]
    # The second confirmation argument is the language, not the kernel name.
    assert asked[0][1] == 'python'


def test_kernel_start_declined_is_cancelled(policy_session, monkeypatch):
    session, console = _kernel_session(policy_session, 'confirm')
    console.refresh_kernel_menu = lambda: list(console.kernel_names)
    console.available_kernels = {}
    monkeypatch.setattr(mcp_sigmund_analyst._GuiBridge, '_run_confirm',
                        lambda self, code, language, *args, **kwargs: False)
    text = _text(session.call_tool(
        'start_python_kernel', {'name_or_python_executable': sys.executable}))
    assert text == mcp_sigmund_analyst.ACTION_CANCELLED
    console.prepare_kernel_off_thread.assert_not_called()
    console.add_prepared_kernel.assert_not_called()


def test_start_python_kernel_description_states_the_policy(policy_session):
    for policy, note in (('disabled', 'DISABLED'),
                         ('confirm', 'approve every command'),
                         ('allow', 'even in unsafe mode')):
        session, _ = _kernel_session(policy_session, policy)
        tools = {t.name: t for t in session.list_tools().tools}
        assert note in (tools['start_python_kernel'].description or ''), policy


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
