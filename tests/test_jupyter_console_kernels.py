"""Tests for the Jupyter console's kernel menu and its "Select Python
executable" flow. No kernel is started: ``JupyterConsoleTab`` is replaced by a
fake class, and the environment preparation (which would run pip) is replaced
by a stub that records what it was asked to do.

The console is constructed without its default kernel tab
(``start_default_kernel=False``); the tabs that the tests do add are fakes.
"""
import os
import sys

import pytest
from qtpy.QtCore import QEvent, Signal
from qtpy.QtWidgets import QMessageBox, QWidget

from pyqt_code_editor.components.jupyter_console import (
    jupyter_console,
    kernel_installer,
)


class FakeTab(QWidget):
    """Stands in for JupyterConsoleTab: a real QWidget (so that it can go
    into the console's tab widget) with the attributes that the console
    reads, but without a kernel. Its kernel manager is whatever the test
    passes; its two signals are never emitted.
    """

    instances = []

    # The console connects these; nothing is ever emitted. (Qt signals must
    # be class attributes: assigned in __init__ they are unbound and cannot
    # be connected.)
    execution_complete = Signal(str, object)
    workspace_updated = Signal(dict)
    cell_finished = Signal(str, object)

    def __init__(self, kernel_name=None, parent=None, *,
                 kernel_spec_manager=None, python_executable=None,
                 display_name=None, temporary_spec_dir=None, kernel_manager=None):
        super().__init__(parent)
        self.kernel_name = kernel_name or 'python3'
        self.display_name = display_name or self.kernel_name
        self.kernel_spec_manager = kernel_spec_manager
        self.python_executable = python_executable
        self.temporary_spec_dir = temporary_spec_dir
        self.kernel_manager = kernel_manager
        self.shutdown = False
        self.workspace_updates = 0
        FakeTab.instances.append(self)

    def shutdown_kernel(self):
        self.shutdown = True
        if self.temporary_spec_dir:
            kernel_installer.remove_temporary_kernelspec(
                self.temporary_spec_dir)
            self.temporary_spec_dir = None

    def update_workspace(self):
        self.workspace_updates += 1


@pytest.fixture
def make_console(qapp, monkeypatch):
    """Builds a JupyterConsole without its default kernel tab, whose tabs
    are FakeTabs. A test replaces
    ``jupyter_console.HomeAwareKernelSpecManager`` before calling it, to
    control the kernelspecs that the kernel menu is built from.
    """
    created = []

    def _make():
        FakeTab.instances = []
        monkeypatch.setattr(jupyter_console, 'JupyterConsoleTab', FakeTab)
        widget = jupyter_console.JupyterConsole(start_default_kernel=False)
        widget.show()
        qapp.processEvents()
        created.append(widget)
        return widget

    yield _make
    for widget in created:
        widget.close()
        widget.deleteLater()
    qapp.processEvents()
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def console(make_console):
    # The menu is built from the real kernelspecs; the "Select Python
    # executable" entry must always be the last entry of the menu.
    return make_console()


def _menu_texts(widget):
    menu = widget.kernel_menu
    return [menu.actions()[i].text()
            for i in range(len(menu.actions()))
            if not menu.actions()[i].isSeparator()]


def _select_action(widget):
    for action in widget.kernel_menu.actions():
        if action.text() == 'Select Python executable':
            return action
    raise AssertionError('the menu has no "Select Python executable" entry')


# ----------------------------------------------------------------------
# The menu
# ----------------------------------------------------------------------
def test_menu_lists_python_kernels_and_the_select_entry(console):
    texts = _menu_texts(console)
    assert 'Select Python executable' == texts[-1]
    # Every installed Python kernelspec is in the menu, under its display
    # name; non-Python kernels are not.
    for name in console.kernel_names:
        spec = console.available_kernels[name]['spec']
        assert spec['display_name'] in texts
    assert all(console.available_kernels[name]['spec']['language'] == 'python'
               for name in console.kernel_names)
    assert 'python3' in console.kernel_names


def test_list_python_kernels_matches_the_menu(console):
    names = console.list_python_kernels()
    assert names == console.kernel_names
    assert 'python3' in names


def test_dangling_kernel_specs_are_not_exposed(make_console, monkeypatch,
                                               caplog):
    """A kernelspec whose environment was removed is left behind on disk. It
    is left out of the kernel list, so that it is neither in the menu nor
    started as a (default) kernel: a kernel that exists takes its place.
    """
    specs = {
        'python3': {'resource_dir': '/r/python3', 'spec': {
            'display_name': 'Python 3', 'language': 'python',
            'argv': [sys.executable, '-m', 'ipykernel_launcher', '-f',
                     '{connection_file}']}},
        'gone': {'resource_dir': '/r/gone', 'spec': {
            'display_name': 'Gone Env', 'language': 'python',
            'argv': ['/no/such/venv/bin/python', '-m', 'ipykernel_launcher',
                     '-f', '{connection_file}']}},
    }

    class FakeSpecManager:
        def get_all_specs(self):
            return specs

    monkeypatch.setattr(jupyter_console, 'HomeAwareKernelSpecManager',
                        FakeSpecManager)
    console = make_console()
    assert list(console.available_kernels) == ['python3']
    assert console.kernel_names == ['python3']
    assert console.list_python_kernels() == ['python3']
    texts = _menu_texts(console)
    assert 'Python 3' in texts
    assert 'Gone Env' not in texts
    # The warning tells which folder to delete
    assert 'Ignoring kernelspec' in caplog.text
    assert "'gone'" in caplog.text and '/r/gone' in caplog.text
    # A dangling default kernel falls back to one that exists
    assert console.add_console_tab('gone') is not None
    assert FakeTab.instances[-1].kernel_name == 'python3'


def test_select_entry_has_an_icon_and_a_tooltip(console):
    action = _select_action(console)
    assert not action.icon().isNull()
    assert action.toolTip()


def test_add_console_tab_uses_the_display_name(console):
    tab = console.add_console_tab('python3')
    assert tab is FakeTab.instances[-1]
    assert tab.display_name == \
        console.available_kernels['python3']['spec']['display_name']
    assert console.tab_widget.tabText(0) == tab.display_name


def test_add_console_tab_falls_back_for_an_unknown_kernel(console):
    assert console.add_console_tab('no-such-kernel') is not None
    assert FakeTab.instances[-1].kernel_name == console.fallback_kernel


def test_add_console_tab_with_an_own_kernelspec_needs_no_fallback(console):
    # A one-off kernel is not an installed kernelspec; its own manager
    # resolves the name, so it must not be replaced by the fallback.
    tab = console.add_console_tab(
        'python', kernel_spec_manager=object(), python_executable='/x/python',
        display_name='myenv')
    assert tab.kernel_name == 'python'
    assert tab.python_executable == '/x/python'
    assert console.tab_widget.tabText(0) == 'myenv'


# ----------------------------------------------------------------------
# The "Select Python executable" flow
# ----------------------------------------------------------------------
def test_select_python_executable_cancelled_in_the_file_dialog(console,
                                                              monkeypatch):
    asked = []
    monkeypatch.setattr(jupyter_console.QFileDialog, 'getOpenFileName',
                        staticmethod(lambda *a, **k: ('', '')))
    monkeypatch.setattr(jupyter_console.QInputDialog, 'getText',
                        staticmethod(lambda *a, **k: asked.append(a) or ('', False)))
    console.select_python_executable()
    assert asked == []  # no name dialog without an executable
    assert FakeTab.instances == []


def test_select_python_executable_with_a_name(console, monkeypatch, tmp_path):
    exe = tmp_path / 'python'
    exe.write_text('')
    started = []
    monkeypatch.setattr(jupyter_console.QFileDialog, 'getOpenFileName',
                        staticmethod(lambda *a, **k: (str(exe), '')))
    monkeypatch.setattr(jupyter_console.QInputDialog, 'getText',
                        staticmethod(lambda *a, **k: ('my-env', True)))
    monkeypatch.setattr(console, 'start_python_executable',
                        lambda path, name=None: started.append((path, name)))
    console.select_python_executable()
    assert started == [(str(exe), 'my-env')]


def test_select_python_executable_name_dialog_cancelled_is_one_off(
        console, monkeypatch, tmp_path):
    exe = tmp_path / 'python'
    exe.write_text('')
    started = []
    monkeypatch.setattr(jupyter_console.QFileDialog, 'getOpenFileName',
                        staticmethod(lambda *a, **k: (str(exe), '')))
    monkeypatch.setattr(jupyter_console.QInputDialog, 'getText',
                        staticmethod(lambda *a, **k: ('', False)))
    monkeypatch.setattr(console, 'start_python_executable',
                        lambda path, name=None: started.append((path, name)))
    console.select_python_executable()
    assert started == [(str(exe), None)]


def test_select_python_executable_reasks_after_an_invalid_name(
        console, monkeypatch, tmp_path):
    exe = tmp_path / 'python'
    exe.write_text('')
    answers = iter([('', True), ('Bad Name', True), ('python3', True),
                    ('my-env', True)])
    warnings = []
    started = []
    monkeypatch.setattr(jupyter_console.QFileDialog, 'getOpenFileName',
                        staticmethod(lambda *a, **k: (str(exe), '')))
    monkeypatch.setattr(jupyter_console.QInputDialog, 'getText',
                        staticmethod(lambda *a, **k: next(answers)))
    monkeypatch.setattr(QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: warnings.append(a[2])))
    monkeypatch.setattr(console, 'start_python_executable',
                        lambda path, name=None: started.append((path, name)))
    console.select_python_executable()
    # Empty, invalid, and a duplicate (python3 is installed) are all refused
    # with a message; the fourth answer is accepted.
    assert len(warnings) == 3
    assert started == [(str(exe), 'my-env')]


def test_start_python_executable_refuses_a_missing_file(console, monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: warnings.append(a[2])))
    assert console.start_python_executable('/no/such/python') is False
    assert len(warnings) == 1
    assert console._starter._thread is None


def test_start_python_executable_prepares_on_a_thread_with_progress(
        console, monkeypatch):
    # The worker thread's work is replaced by a stub that only records the
    # request: no pip, no kernels.
    requests = []
    results = []

    def fake_start(python_executable, name):
        requests.append((python_executable, name))

    monkeypatch.setattr(console._starter, 'start', fake_start)
    monkeypatch.setattr(console, '_on_environment_prepared',
                        lambda result: results.append(result))
    exe = sys.executable
    assert console.start_python_executable(exe, 'myenv') is True
    assert requests == [(exe, 'myenv')]
    dialog = console._progress_dialog
    assert dialog is not None
    # Modal and without a cancel button: the user waits for it to finish.
    assert dialog.windowModality() == jupyter_console.Qt.WindowModal
    assert dialog.labelText().startswith('Preparing environment myenv')
    # The outcome closes the dialog again.
    console._on_environment_prepared({'ok': True})
    assert results == [{'ok': True}]
    console._close_progress_dialog()
    assert console._progress_dialog is None


def test_on_environment_prepared_adds_a_tab_or_shows_the_error(
        console, monkeypatch):
    warnings = []
    monkeypatch.setattr(QMessageBox, 'warning',
                        staticmethod(lambda *a, **k: warnings.append(a[2])))
    console._progress_dialog = None
    console._on_environment_prepared({'ok': False, 'error': 'no pip'})
    assert warnings == ['The environment could not be started:\n\nno pip']
    assert FakeTab.instances == []

    root, kernel_name, manager = kernel_installer.write_temporary_kernelspec(
        '/venv/bin/python', display_name='myenv')
    try:
        result = {
            'ok': True, 'python_executable': '/venv/bin/python', 'name': None,
            'kernel_name': kernel_name, 'display_name': 'myenv',
            'kernel_spec_manager': manager, 'temporary_spec_dir': root}
        console._on_environment_prepared(result)
        tab = FakeTab.instances[-1]
        assert tab.kernel_name == kernel_name
        assert tab.python_executable == '/venv/bin/python'
        assert tab.temporary_spec_dir == root
        assert console.tab_widget.tabText(0) == 'myenv'
    finally:
        kernel_installer.remove_temporary_kernelspec(root)


def test_add_prepared_kernel_refreshes_the_menu_for_a_remembered_environment(
        console, monkeypatch):
    refreshed = []

    def fake_refresh():
        refreshed.append(True)
        # What the real refresh does after the spec was installed: the new
        # kernel is among the available ones.
        console.available_kernels['myenv'] = {
            'resource_dir': '/r', 'spec': {
                'display_name': 'myenv', 'language': 'python',
                'argv': ['/venv/bin/python']}}
        return list(console.available_kernels)

    monkeypatch.setattr(console, 'refresh_kernel_menu', fake_refresh)
    result = {'ok': True, 'python_executable': '/venv/bin/python',
              'name': 'myenv', 'kernel_name': 'myenv', 'display_name': 'myenv',
              'kernel_spec_manager': None, 'temporary_spec_dir': None}
    console.add_prepared_kernel(result)
    assert refreshed == [True]
    assert FakeTab.instances[-1].kernel_name == 'myenv'
    assert FakeTab.instances[-1].python_executable == '/venv/bin/python'


def test_add_prepared_kernel_refuses_a_remembered_kernel_that_is_not_found(
        console, monkeypatch):
    # The spec was installed, but it does not show up (e.g. a kernel directory
    # that is not searched). Starting another kernel instead would silently
    # run code in the wrong environment, so this is an error.
    import pytest as _pytest
    monkeypatch.setattr(console, 'refresh_kernel_menu', lambda: [])
    result = {'ok': True, 'python_executable': '/venv/bin/python',
              'name': 'myenv', 'kernel_name': 'myenv', 'display_name': 'myenv',
              'kernel_spec_manager': None, 'temporary_spec_dir': None}
    with _pytest.raises(kernel_installer.KernelSetupError) as excinfo:
        console.add_prepared_kernel(result)
    assert 'not among the available kernels' in str(excinfo.value)
    assert FakeTab.instances == []


def test_add_prepared_kernel_does_not_refresh_for_a_one_off(console,
                                                            monkeypatch):
    refreshed = []
    monkeypatch.setattr(console, 'refresh_kernel_menu',
                        lambda: refreshed.append(True))
    console.add_prepared_kernel({
        'ok': True, 'python_executable': '/venv/bin/python', 'name': None,
        'kernel_name': 'sigmund-one-off', 'display_name': 'myenv',
        'kernel_spec_manager': object(), 'temporary_spec_dir': None})
    assert refreshed == []


# ----------------------------------------------------------------------
# Tabs, the environment manager, and the active kernel
# ----------------------------------------------------------------------
def test_changing_tabs_updates_the_environment_manager(console, qapp):
    from pyqt_code_editor.environment_manager import environment_manager
    # The environment manager only keeps paths that exist (a bare 'python3'
    # has none), so the test uses real interpreters.
    exe = sys.executable
    console.add_console_tab('python3', python_executable=exe)
    console.add_console_tab("python3", python_executable=sys.executable)
    console.tab_widget.setCurrentIndex(1)
    qapp.processEvents()
    assert environment_manager.name == 'python3'
    # A tab without an interpreter of its own leaves the previous one in place
    console.tab_widget.setCurrentIndex(0)
    qapp.processEvents()
    assert environment_manager.name == 'python3'
    assert environment_manager.path == exe
    assert environment_manager.language == 'python'


def test_active_kernel_info(console):
    assert console.active_kernel_info() is None
    console.add_console_tab('python3', python_executable='/a/python')
    console.add_console_tab('python3', python_executable='/b/python',
                            display_name='other')
    info = console.active_kernel_info()
    assert info['name'] == 'python3'
    assert info['display_name'] == 'other'
    assert info['python_executable'] == '/b/python'
    assert info['language'] == 'python'
    assert info['kernel_pid'] is None  # the fake has no kernel process
    assert info['tab_index'] == 1
    assert info['tab_count'] == 2
    # The other tab is listed under its tab title
    assert info['other_kernels'] == [FakeTab.instances[0].display_name]


def test_kernel_pid_of_a_running_kernel(console):
    class Process:
        pid = 4242

    class Manager:
        provisioner = type('Provisioner', (), {'process': Process()})()

    tab = FakeTab(kernel_manager=Manager())
    assert console._kernel_pid(tab) == 4242
    assert console._kernel_pid(FakeTab(kernel_manager=Manager())) == 4242
    # No process (yet): no pid
    assert console._kernel_pid(
        FakeTab(kernel_manager=type('M', (), {'provisioner': None})())) is None


def test_closing_a_tab_shuts_down_its_kernel_and_removes_its_temporary_spec(
        console):
    root, kernel_name, manager = kernel_installer.write_temporary_kernelspec(
        '/venv/bin/python')
    tab = console.add_console_tab(
        kernel_name, kernel_spec_manager=manager, python_executable='/venv/bin/python',
        temporary_spec_dir=root)
    assert os.path.isdir(root)
    console.close_tab(0)
    assert tab.shutdown
    assert not os.path.exists(root)
    # Closing the last tab opens a fresh default tab
    assert console.tab_widget.count() == 1


def test_prepare_kernel_off_thread_refuses_while_another_is_preparing(
        console, monkeypatch):
    class AliveThread:
        @staticmethod
        def is_alive():
            return True

    console._starter._thread = AliveThread()
    with pytest.raises(RuntimeError) as excinfo:
        console.prepare_kernel_off_thread('/venv/bin/python')
    assert 'still being prepared' in str(excinfo.value)


def test_prepare_kernel_off_thread_prepares_without_dialogs(console,
                                                            monkeypatch):
    calls = []
    monkeypatch.setattr(kernel_installer, 'prepare_environment',
                        lambda path, name=None: calls.append((path, name)) or {})
    console._starter._thread = None
    assert console.prepare_kernel_off_thread('/venv/bin/python', 'myenv') == {}
    assert calls == [('/venv/bin/python', 'myenv')]


def test_close_progress_dialog_without_a_dialog(console):
    console._close_progress_dialog()
    assert console._progress_dialog is None
