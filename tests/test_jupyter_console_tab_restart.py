"""When the kernel of a tab dies and is restarted in place, the tab must
relink to the new kernel: drop the bookkeeping of the old one (a workspace
query that was in flight would otherwise block every later update) and ask
the new kernel for its workspace right away.

No kernel is started: the kernel manager and the console widget are fakes.
"""
from concurrent.futures import Future

from qtpy.QtCore import QObject, Signal
from qtpy.QtWidgets import QWidget

from pyqt_code_editor.components.jupyter_console import jupyter_console_tab


class _Channel(QObject):
    message_received = Signal(object)


class _Client(QObject):
    def __init__(self):
        super().__init__()
        self.iopub_channel = _Channel()
        self.shell_channel = _Channel()
        self.sent = []
        self._count = 0

    def start_channels(self):
        pass

    def stop_channels(self):
        pass

    def execute(self, code, **kwargs):
        self._count += 1
        self.sent.append(code)
        return f'msg-{self._count}'


class _KernelManager(QObject):
    kernel_restarted = Signal()

    def __init__(self, *args, **kwargs):
        super().__init__()
        self.has_kernel = True
        self.kernel_spec = type('Spec', (), {'argv': ['/venv/bin/python']})()
        self._client = _Client()

    def start_kernel(self):
        pass

    def client(self):
        return self._client


class _ConsoleWidget(QWidget):
    executed = Signal(object)
    executing = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.kernel_manager = None
        self._kernel_client = None
        self._request_info = {'execute': {}}
        self.kernel_widget_restarts = []

    @property
    def kernel_client(self):
        return self._kernel_client

    @kernel_client.setter
    def kernel_client(self, client):
        self._kernel_client = client
        if client is not None:
            # As the real widget does when it is given a client
            client.iopub_channel.message_received.connect(self._dispatch)

    def _dispatch(self, msg):
        pass

    def set_default_style(self, **kwargs):
        pass

    def setStyleSheet(self, stylesheet):
        pass

    def request_restart_kernel(self):
        self.kernel_widget_restarts.append(True)


def _make_tab(monkeypatch, qapp):
    monkeypatch.setattr(jupyter_console_tab, 'QtKernelManager', _KernelManager)
    monkeypatch.setattr(jupyter_console_tab, 'RichJupyterWidget', _ConsoleWidget)
    tab = jupyter_console_tab.JupyterConsoleTab(kernel_name='python3')
    tab.kernel_manager.shutting_down = False
    tab.kernel_manager.restart_kernel = lambda now=True: None
    # The fake widget's record of restart requests (the console's restart
    # button goes through the widget, see restart_kernel).
    tab.kernel_widget_restarts = tab.jupyter_widget.kernel_widget_restarts
    # Kept alive until the test ends: a QObject that outlives the
    # QApplication aborts in Qt's destructor.
    _alive.append(tab)
    return tab


_alive = []


def _answer(tab, msg_id, table):
    """The kernel's reply to the workspace query ``msg_id``."""
    import json
    tab._handle_iopub_message({
        'msg_type': 'stream', 'parent_header': {'msg_id': msg_id},
        'content': {'text': json.dumps(table)}})
    tab._handle_iopub_message({
        'msg_type': 'status', 'parent_header': {'msg_id': msg_id},
        'content': {'execution_state': 'idle'}})


def test_a_restarted_kernel_relinks_the_workspace(monkeypatch, qapp):
    tab = _make_tab(monkeypatch, qapp)
    updates = []
    tab.workspace_updated.connect(updates.append)
    # The kernel died while a workspace query was in flight (as it does when
    # a cell crashes the kernel), and left other bookkeeping behind too.
    tab._updating_workspace = True
    tab._pending_messages['dead'] = Future()
    tab._accumulated_outputs['dead'] = {'text_parts': ['x'], 'contents': []}
    tab._pending_replies['dead-reply'] = Future()
    tab.execution_state = 'busy'
    n_sent = len(tab.kernel_client.sent)

    tab.kernel_manager.kernel_restarted.emit()

    # The old kernel's requests are gone, and the tab is idle again
    assert tab._accumulated_outputs == {}
    assert tab._pending_replies == {}
    assert tab.execution_state == 'idle'
    # ... and the new kernel was asked for its workspace right away
    assert len(tab.kernel_client.sent) == n_sent + 1
    (new_id,) = tab._pending_messages
    assert new_id != 'dead'
    assert tab._updating_workspace is True
    # The new kernel's answer reaches the workspace explorer, and the tab is
    # ready for the next update
    _answer(tab, new_id, {'a': {'type': 'int', 'preview': '1'}})
    assert updates == [{'a': {'type': 'int', 'preview': '1'}}]
    assert tab._pending_messages == {}
    assert tab._updating_workspace is False


def test_update_workspace_while_the_kernel_is_being_killed_is_skipped(monkeypatch, qapp):
    """OpenSesame's forced kill: _finish_experiment refreshes the workspace
    while the kernel is being killed and restarted. That query would go to
        the dying kernel, never be answered, and block every later update.
    """
    tab = _make_tab(monkeypatch, qapp)
    tab.kernel_manager.shutting_down = True
    tab.update_workspace()
    assert tab.kernel_client.sent == []
    assert tab._updating_workspace is False


def test_update_workspace_without_a_kernel_is_skipped(monkeypatch, qapp):
    tab = _make_tab(monkeypatch, qapp)
    tab.kernel_manager.has_kernel = False
    tab.update_workspace()
    assert tab.kernel_client.sent == []
    assert tab._updating_workspace is False


def test_a_silent_kernel_does_not_block_the_workspace_forever(monkeypatch, qapp):
    """The kernel is alive but never answers the query (as when it is wedged).
    After the timeout the tab gives up, and the next update goes out. The
        explorer keeps its contents rather than being emptied.
    """
    tab = _make_tab(monkeypatch, qapp)
    updates = []
    tab.workspace_updated.connect(updates.append)
    tab.update_workspace()
    (stale_id,) = tab._pending_messages
    assert tab._updating_workspace is True
    # In the meantime another update is asked for: skipped, as ever
    tab.update_workspace()
    assert len(tab.kernel_client.sent) == 1
    # The timeout fires
    tab._on_workspace_query_timeout(tab._pending_messages[stale_id])
    assert tab._pending_messages == {}
    assert tab._updating_workspace is False
    assert updates == []
    # ... and the tab is usable again
    tab.update_workspace()
    (new_id,) = tab._pending_messages
    _answer(tab, new_id, {'a': {'type': 'int', 'preview': '1'}})
    assert updates == [{'a': {'type': 'int', 'preview': '1'}}]
    # A late timeout for a query that was answered in time changes nothing
    tab.update_workspace()
    (late_id,) = tab._pending_messages
    _answer(tab, late_id, {'b': {'type': 'int', 'preview': '2'}})
    assert updates[-1] == {'b': {'type': 'int', 'preview': '2'}}
    tab._on_workspace_query_timeout(Future())
    assert tab._updating_workspace is False


def test_a_timeout_during_a_restart_leaves_the_query_to_the_relink(monkeypatch, qapp):
    """When the kernel is gone (it is being restarted), the timeout does
    nothing: _on_kernel_restarted drops the query and starts a new one.
    """
    tab = _make_tab(monkeypatch, qapp)
    tab.update_workspace()
    future = next(iter(tab._pending_messages.values()))
    tab.kernel_manager.has_kernel = False
    tab._on_workspace_query_timeout(future)
    assert tab._updating_workspace is True
    assert list(tab._pending_messages.values()) == [future]


def test_force_restart_kernel_relinks_through_a_signal(monkeypatch, qapp):
    """A forced restart is not announced by qtconsole; the tab announces it
    itself, so that the relink runs on the GUI thread also when the restart
    was started from a worker thread.
    """
    tab = _make_tab(monkeypatch, qapp)
    restarted = []
    monkeypatch.setattr(tab.kernel_manager, 'restart_kernel',
                        lambda now: restarted.append(now))
    relinked = []
    tab.kernel_relinked.connect(lambda: relinked.append(True))
    assert tab.force_restart_kernel(now=True) is True
    assert restarted == [True]
    assert relinked == [True]
    # Nothing to restart: nothing happens
    tab.kernel_manager.has_kernel = False
    assert tab.force_restart_kernel() is False
    assert restarted == [True]


def test_the_dialog_restart_of_the_console_is_untouched(monkeypatch, qapp):
    """The console's restart button asks for confirmation first (qtconsole's
    request_restart_kernel); the forced restart is a separate method.
    """
    tab = _make_tab(monkeypatch, qapp)
    assert tab.restart_kernel() is True
    assert tab.kernel_widget_restarts == [True]
    assert tab.kernel_client.sent == []
