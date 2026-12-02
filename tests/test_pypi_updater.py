"""Tests for the pypi_updater module."""

import os
import threading
import time

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from pyqt_code_editor.pypi_updater import (
    UpdateChecker,
    UpdateController,
    UpdateInfo,
    build_update_script,
    core,
)

UPDATES = [
    UpdateInfo('pyqt-code-editor', '1.6.1', '1.7.0'),
    UpdateInfo('sigmund-mcp-relay', '0.3.0', '0.4.0'),
]


def patch_checker(monkeypatch, installed=None, latest=None,
                  break_system=False):
    """Patches the core module so that package info comes from fixtures
    instead of the real environment and PyPI.
    """
    installed = installed or {
        'pyqt-code-editor': '1.6.1', 'jedi': '0.1.0', 'no-network': '1.0.0'}
    latest = latest or {
        'pyqt-code-editor': '1.7.0', 'jedi': '0.1.0', 'no-network': None}
    monkeypatch.setattr(core, '_installed_versions', lambda: installed)
    monkeypatch.setattr(
        core, 'requires_break_system_packages', lambda: break_system)
    monkeypatch.setattr(
        core, 'latest_pypi_version',
        lambda name, prereleases=False, timeout=None: latest[name])


def test_build_update_script_pinned():
    script = build_update_script(
        UPDATES, python_executable='/usr/bin/python3',
        break_system_packages=False)
    assert script == (
        '# The following packages can be updated through pip:\n'
        '# - pyqt-code-editor from 1.6.1 to 1.7.0\n'
        '# - sigmund-mcp-relay from 0.3.0 to 0.4.0\n'
        '!/usr/bin/python3 -m pip install '
        'pyqt-code-editor==1.7.0 sigmund-mcp-relay==0.4.0 '
        '--upgrade --no-cache-dir --upgrade-strategy only-if-needed'
    )


def test_build_update_script_no_updates():
    assert build_update_script([]) is None


def test_build_update_script_unpinned_bare_pip(monkeypatch):
    monkeypatch.setattr(
        core, 'requires_break_system_packages', lambda: False)
    script = build_update_script(
        [UpdateInfo('foo', '1.0', '2.0')], pin_versions=False)
    assert script.splitlines()[-1] == (
        '!pip install foo --upgrade --no-cache-dir '
        '--upgrade-strategy only-if-needed'
    )


def test_build_update_script_break_system_packages():
    script = build_update_script(UPDATES, break_system_packages=True)
    assert script.endswith('--break-system-packages')


def test_build_update_script_quotes_paths(monkeypatch):
    monkeypatch.setattr('sys.platform', 'win32')
    script = build_update_script(
        [UpdateInfo('foo', '1', '2')],
        python_executable=r'C:\Program Files\app\python.exe',
        break_system_packages=False)
    assert '"C:\\Program Files\\app\\python.exe" -m pip' in script
    monkeypatch.setattr('sys.platform', 'linux')
    script = build_update_script(
        [UpdateInfo('foo', '1', '2')],
        python_executable='/opt/my app/python',
        break_system_packages=False)
    assert "'/opt/my app/python' -m pip" in script


def test_checker(monkeypatch):
    patch_checker(monkeypatch)
    checker = UpdateChecker(
        ['pyqt_code_editor', 'jedi', 'not-installed', 'no-network'])
    updates = checker.check()
    # Only pyqt-code-editor is outdated; jedi is up to date, not-installed is
    # not installed, and no-network has no PyPI info
    assert updates == [UpdateInfo('pyqt-code-editor', '1.6.1', '1.7.0')]
    assert checker.break_system_packages is False
    assert checker.updates is updates


def test_checker_canonicalizes(monkeypatch):
    patch_checker(monkeypatch)
    checker = UpdateChecker(['PyQt_Code_Editor', 'pyqt-code-editor', 'jedi'])
    assert checker.packages == ['pyqt-code-editor', 'jedi']


def test_latest_pypi_version(monkeypatch):
    releases = {
        '1.0.0': [{'yanked': False}, {'yanked': False}],
        '1.1.0': [{'yanked': False}],
        '1.2.0': [{'yanked': True}],      # fully yanked → ignored
        '1.3.0': [],                      # no files → ignored
        '2.0.0a1': [{'yanked': False}],  # prerelease
        'not.a.version': [{'yanked': False}],  # invalid → ignored
    }
    monkeypatch.setattr(
        core, '_fetch_releases', lambda name, timeout=None: releases)
    assert core.latest_pypi_version('foo') == '1.1.0'
    assert core.latest_pypi_version('foo', prereleases=True) == '2.0.0a1'


def test_latest_pypi_version_error(monkeypatch):

    def raise_error(name, timeout=None):
        raise core.urllib.error.URLError('no network')

    monkeypatch.setattr(core, '_fetch_releases', raise_error)
    assert core.latest_pypi_version('foo') is None


def test_parse_version():
    assert core._parse_version('1.2.3') == core.Version('1.2.3')
    assert core._parse_version('not.a.version') is None


def test_check_async(monkeypatch):
    patch_checker(monkeypatch)
    checker = UpdateChecker(['pyqt_code_editor'])
    done = threading.Event()
    result = []
    checker.check_async(
        lambda updates: (result.extend(updates), done.set()))
    assert done.wait(5)
    assert result == [UpdateInfo('pyqt-code-editor', '1.6.1', '1.7.0')]


def test_check_async_error(monkeypatch):

    def fail(name, prereleases=False, timeout=None):
        raise RuntimeError('boom')

    monkeypatch.setattr(core, 'latest_pypi_version', fail)
    monkeypatch.setattr(core, '_installed_versions', lambda: {'foo': '1.0'})
    monkeypatch.setattr(
        core, 'requires_break_system_packages', lambda: False)
    checker = UpdateChecker(['foo'])
    done = threading.Event()
    error = []
    checker.check_async(
        lambda updates: done.set(),
        on_error=lambda e: (error.append(e), done.set()))
    assert done.wait(5)
    assert len(error) == 1
    assert isinstance(error[0], RuntimeError)


def test_update_controller(monkeypatch):
    from qtpy.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    patch_checker(monkeypatch)
    controller = UpdateController(['pyqt_code_editor'])
    done = threading.Event()
    result = []
    controller.updates_found.connect(
        lambda updates: (result.extend(updates), done.set()))
    controller.start()
    deadline = time.time() + 5
    while not done.is_set() and time.time() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert done.is_set()
    assert result == [UpdateInfo('pyqt-code-editor', '1.6.1', '1.7.0')]
    script = controller.update_script()
    assert script is not None
    assert 'pyqt-code-editor==1.7.0' in script
