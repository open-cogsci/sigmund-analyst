"""Tests for ``components/jupyter_console/kernel_installer``: starting a
Jupyter kernel from a Python executable that the user picked from disk.

The functions under test run commands in the target environment; here they
run against harmless stand-ins: the test's own interpreter (which has
ipykernel) and ``/bin/true``-style fakes for the "not a Python" cases. The
install steps are never actually executed: ``subprocess.run`` is monkeypatched
where a command would otherwise install a package.
"""
import json
import os
import shutil
import sys

import pytest

from pyqt_code_editor.components.jupyter_console import kernel_installer


# ----------------------------------------------------------------------
# validate_kernel_name
# ----------------------------------------------------------------------
def test_valid_kernel_names():
    for name in ('my-env', 'my_env.2', 'a', 'python3', 'x.y-z_w'):
        assert kernel_installer.validate_kernel_name(name) is None, name


def test_invalid_kernel_names():
    for name in ('', '   ', 'My-Env', 'a b', 'a/b', 'x*y', 'é'):
        error = kernel_installer.validate_kernel_name(name)
        assert error is not None, name
        assert error.endswith('.'), name


def test_empty_name_asks_for_a_name():
    assert 'enter a name' in kernel_installer.validate_kernel_name('')


def test_upper_case_name_is_rejected():
    # jupyter_client lower-cases names when it looks them up, so an upper-case
    # name would never be found: it is rejected up front.
    assert 'lower case' in kernel_installer.validate_kernel_name('My-Env')


def test_duplicate_name_is_rejected_case_insensitively():
    assert 'already exists' in kernel_installer.validate_kernel_name(
        'heymans', ['heymans'])
    assert 'already exists' in kernel_installer.validate_kernel_name(
        'heymans', ['HEYMANS'])
    assert kernel_installer.validate_kernel_name('heymans', ['other']) is None


# ----------------------------------------------------------------------
# python_executable_filter / is_python_executable
# ----------------------------------------------------------------------
def test_filter_lists_common_names_but_allows_any_file():
    assert 'python.exe' in kernel_installer.python_executable_filter()
    assert 'All files' in kernel_installer.python_executable_filter()


def test_is_python_executable(tmp_path):
    path = tmp_path / 'python'
    path.write_text('')
    assert kernel_installer.is_python_executable(str(path))
    assert not kernel_installer.is_python_executable(str(tmp_path))
    assert not kernel_installer.is_python_executable(str(tmp_path / 'nope'))
    assert not kernel_installer.is_python_executable('')
    # A symlink to a Python executable counts (a common layout)
    link = tmp_path / 'python-link'
    try:
        link.symlink_to(sys.executable)
    except OSError:
        pytest.skip('cannot create symlinks here')
    assert kernel_installer.is_python_executable(str(link))


# ----------------------------------------------------------------------
# has_module
# ----------------------------------------------------------------------
def test_has_module_for_this_interpreter():
    assert kernel_installer.has_module(sys.executable, 'ipykernel') is True
    assert kernel_installer.has_module(
        sys.executable, 'no_such_module_xyz') is False


def test_has_module_with_a_non_python_executable(tmp_path):
    # A program that is not a Python interpreter ignores the -c argument and
    # exits with some status that is neither 0 (found) nor 1 (not found).
    script = tmp_path / 'not-python'
    script.write_text('#!/bin/sh\nexit 42\n')
    script.chmod(0o755)
    with pytest.raises(kernel_installer.KernelSetupError) as excinfo:
        kernel_installer.has_module(str(script), 'ipykernel')
    assert 'status 42' in str(excinfo.value)


def test_has_module_with_a_missing_executable():
    with pytest.raises(kernel_installer.KernelSetupError) as excinfo:
        kernel_installer.has_module('/no/such/python', 'ipykernel')
    assert 'Could not run' in str(excinfo.value)


def test_has_module_with_a_broken_interpreter(tmp_path):
    # Exit status 2 (a syntax error would be 1 in our check): not 0 or 1,
    # so the check itself failed and must be reported as such.
    script = tmp_path / 'broken-python'
    script.write_text('#!/bin/sh\nexit 2\n')
    script.chmod(0o755)
    with pytest.raises(kernel_installer.KernelSetupError) as excinfo:
        kernel_installer.has_module(str(script), 'ipykernel')
    assert 'status 2' in str(excinfo.value)


# ----------------------------------------------------------------------
# ensure_ipykernel
# ----------------------------------------------------------------------
class _Result:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def test_ensure_ipykernel_does_nothing_when_installed(monkeypatch):
    runs = []
    monkeypatch.setattr(kernel_installer, 'has_module', lambda exe, mod: True)
    monkeypatch.setattr(kernel_installer, '_run',
                        lambda argv, timeout: runs.append(argv))
    kernel_installer.ensure_ipykernel(sys.executable)
    assert runs == []


def test_ensure_ipykernel_uses_pip_when_available(monkeypatch):
    # First call (ipykernel) -> missing; second call (pip) -> present;
    # the verification call after the install -> present.
    present = {'ipykernel': False, 'pip': True}
    calls = []
    runs = []

    def fake_has_module(exe, module):
        calls.append(module)
        if module == 'ipykernel' and runs:
            return True  # installed by the fake install below
        return present[module]

    def fake_run(argv, timeout):
        runs.append(argv)
        return _Result(0)

    monkeypatch.setattr(kernel_installer, 'has_module', fake_has_module)
    monkeypatch.setattr(kernel_installer, '_run', fake_run)
    kernel_installer.ensure_ipykernel('/venv/bin/python')
    assert runs == [['/venv/bin/python', '-m', 'pip', 'install', 'ipykernel']]
    assert calls == ['ipykernel', 'pip', 'ipykernel']


def test_ensure_ipykernel_uses_uv_pip_when_there_is_no_pip(monkeypatch):
    # A uv-created environment: no pip, so `uv pip` is used.
    def fake_has_module(exe, module):
        return module in ('ipykernel',) and bool(runs)

    runs = []
    monkeypatch.setattr(kernel_installer, 'has_module', fake_has_module)
    monkeypatch.setattr(kernel_installer, '_run',
                        lambda argv, timeout: runs.append(argv) or _Result(0))
    monkeypatch.setattr(kernel_installer.shutil, 'which',
                        lambda name: '/usr/bin/uv' if name == 'uv' else None)
    kernel_installer.ensure_ipykernel('/venv/bin/python')
    assert runs == [['uv', 'pip', 'install', '--python', '/venv/bin/python',
                     'ipykernel']]


def test_ensure_ipykernel_without_pip_or_uv(monkeypatch):
    monkeypatch.setattr(kernel_installer, 'has_module', lambda exe, mod: False)
    monkeypatch.setattr(kernel_installer.shutil, 'which', lambda name: None)
    monkeypatch.setattr(
        kernel_installer, '_run',
        lambda argv, timeout: pytest.fail('a command was run'))
    with pytest.raises(kernel_installer.KernelSetupError) as excinfo:
        kernel_installer.ensure_ipykernel('/venv/bin/python')
    assert 'uv' in str(excinfo.value)


def test_ensure_ipykernel_reports_a_failing_install(monkeypatch):
    monkeypatch.setattr(kernel_installer, 'has_module', lambda exe, mod: False)
    monkeypatch.setattr(kernel_installer, '_run',
                        lambda argv, timeout: _Result(1, stderr='no network'))
    with pytest.raises(kernel_installer.KernelSetupError) as excinfo:
        kernel_installer.ensure_ipykernel('/venv/bin/python')
    # The installer's own output is passed on, so that the user can see why
    assert 'no network' in str(excinfo.value)
    assert 'status 1' in str(excinfo.value)


def test_ensure_ipykernel_verifies_the_install(monkeypatch):
    # The install command "succeeds", but ipykernel is still not importable
    # afterwards (it went into another environment).
    monkeypatch.setattr(kernel_installer, 'has_module', lambda exe, mod: False)
    monkeypatch.setattr(kernel_installer, '_run',
                        lambda argv, timeout: _Result(0))
    with pytest.raises(kernel_installer.KernelSetupError) as excinfo:
        kernel_installer.ensure_ipykernel('/venv/bin/python')
    assert 'still not importable' in str(excinfo.value)


# ----------------------------------------------------------------------
# Kernelspecs
# ----------------------------------------------------------------------
def test_write_temporary_kernelspec(tmp_path):
    exe = str(tmp_path / 'python')
    exe_obj = tmp_path / 'python'
    exe_obj.write_text('')
    root, kernel_name, manager = kernel_installer.write_temporary_kernelspec(
        exe, display_name='demo')
    try:
        with open(os.path.join(root, kernel_name, 'kernel.json')) as fd:
            spec = json.load(fd)
        # The same shape as `python -m ipykernel install` writes
        assert spec['argv'] == [exe, '-Xfrozen_modules=off', '-m',
                                'ipykernel_launcher', '-f', '{connection_file}']
        assert spec['display_name'] == 'demo'
        assert spec['language'] == 'python'
        assert spec['metadata']['supported_encryption'] == ['curve']
        # The manager that comes with it resolves the kernel name to the
        # temporary directory, before any installed kernelspec of that name.
        assert manager.kernel_dirs[0] == root
        resolved = manager.get_kernel_spec(kernel_name)
        assert resolved.argv[0] == exe
        assert resolved.resource_dir == os.path.join(root, kernel_name)
    finally:
        kernel_installer.remove_temporary_kernelspec(root)
    assert not os.path.exists(root)


def test_remove_temporary_kernelspec_tolerates_a_missing_directory():
    kernel_installer.remove_temporary_kernelspec(None)
    kernel_installer.remove_temporary_kernelspec('/no/such/dir')


def test_describe_executable():
    assert kernel_installer.describe_executable('/x/myenv/bin/python') == 'myenv'
    assert kernel_installer.describe_executable(
        '/x/myenv/Scripts/python.exe') == 'myenv'
    # A bare interpreter (no bin/ or Scripts/ folder): the folder name
    assert kernel_installer.describe_executable('/x/python') == 'x'
    assert kernel_installer.describe_executable('/x/y/bin/python') == 'y'


# ----------------------------------------------------------------------
# resolve_python_kernel
# ----------------------------------------------------------------------
SPECS = {
    'heymans': {'resource_dir': '/r/heymans', 'spec': {
        'display_name': 'Heymans Lab', 'language': 'python',
        'argv': ['/h/.venv/bin/python']}},
    'ir': {'resource_dir': '/r/ir', 'spec': {
        'display_name': 'R', 'language': 'ir', 'argv': ['ir']},
    },
}


def test_resolve_by_kernel_name():
    assert kernel_installer.resolve_python_kernel('heymans', SPECS) == \
        ('kernel', 'heymans')


def test_resolve_by_display_name():
    assert kernel_installer.resolve_python_kernel('Heymans Lab', SPECS) == \
        ('kernel', 'heymans')


def test_resolve_by_path(tmp_path):
    exe = tmp_path / 'python'
    exe.write_text('')
    # Absolute, relative to a base directory, and relative to the cwd
    assert kernel_installer.resolve_python_kernel(str(exe), SPECS) == \
        ('executable', str(exe))
    assert kernel_installer.resolve_python_kernel(
        'python', SPECS, base_directory=str(tmp_path)) == \
        ('executable', str(exe))
    # A bare name that exists in the project folder wins over a command of
    # the same name on the search path
    assert kernel_installer.resolve_python_kernel(
        'python', SPECS, base_directory=str(tmp_path)) == \
        ('executable', str(tmp_path / 'python'))


def test_resolve_a_bare_name_on_the_search_path():
    kind, value = kernel_installer.resolve_python_kernel('sh', SPECS)
    assert kind == 'executable'
    assert os.path.isabs(value) and value.endswith('sh')


def test_resolve_nothing():
    for target in ('', '   ', 'no-such-kernel-or-command-xyz', '/no/such/file'):
        assert kernel_installer.resolve_python_kernel(target, SPECS) == \
            (None, None), target


def test_resolve_kernel_name_wins_over_a_file():
    # A kernelspec named like a file in the project folder is still a kernel
    specs = {'data': {'spec': {'display_name': 'data', 'language': 'python'}}}
    assert kernel_installer.resolve_python_kernel('data', specs) == \
        ('kernel', 'data')


def test_resolve_accepts_a_list_of_names():
    assert kernel_installer.resolve_python_kernel('heymans', ['heymans']) == \
        ('kernel', 'heymans')


# ----------------------------------------------------------------------
# Dangling kernelspecs
# ----------------------------------------------------------------------
def _spec(argv, language='python', metadata=None):
    return {'argv': argv, 'language': language, 'display_name': 'env',
            'metadata': metadata or {}}


def test_missing_kernel_executable_for_paths():
    assert kernel_installer.missing_kernel_executable(
        _spec([sys.executable, '-m', 'ipykernel_launcher'])) is None
    assert kernel_installer.missing_kernel_executable(
        _spec(['/no/such/venv/bin/python'])) == '/no/such/venv/bin/python'


def test_missing_kernel_executable_for_bare_names():
    # Names that jupyter_client replaces by the running interpreter
    for name in ('python', 'python3', 'python%d.%d' % sys.version_info[:2]):
        assert kernel_installer.missing_kernel_executable(_spec([name])) is None
    # Other bare names must be on the search path
    assert kernel_installer.missing_kernel_executable(_spec(['sh'])) is None
    assert kernel_installer.missing_kernel_executable(
        _spec(['no-such-command-xyz'])) == 'no-such-command-xyz'


def test_missing_kernel_executable_keeps_what_it_cannot_judge():
    assert kernel_installer.missing_kernel_executable({}) is None
    assert kernel_installer.missing_kernel_executable(_spec([])) is None
    assert kernel_installer.missing_kernel_executable(_spec([''])) is None
    # A template that jupyter_client fills in when the kernel starts
    assert kernel_installer.missing_kernel_executable(
        _spec(['{prefix}/bin/python'])) is None
    # A spec that leaves launching to a provisioner
    assert kernel_installer.missing_kernel_executable(
        _spec(['/no/such/python'],
              metadata={'kernel_provisioner': {'provisioner_name': 'x'}})) \
        is None


def test_drop_dangling_kernel_specs(caplog):
    specs = {
        'ok': {'resource_dir': '/r/ok', 'spec': _spec([sys.executable])},
        'gone': {'resource_dir': '/r/gone',
                 'spec': _spec(['/no/such/python'])},
        'ir': {'resource_dir': '/r/ir', 'spec': _spec(['sh'], language='ir')},
    }
    intact = kernel_installer.drop_dangling_kernel_specs(specs)
    # Kept in order; only the dangling one is gone (whatever its language)
    assert list(intact) == ['ok', 'ir']
    # The warning names the folder to delete
    assert 'Ignoring kernelspec' in caplog.text
    assert "'gone'" in caplog.text and '/r/gone' in caplog.text


def test_drop_dangling_kernel_specs_with_a_real_manager():
    intact_root, name, intact_manager = \
        kernel_installer.write_temporary_kernelspec(sys.executable)
    gone_root, _, gone_manager = \
        kernel_installer.write_temporary_kernelspec('/no/such/python')
    try:
        assert name in kernel_installer.drop_dangling_kernel_specs(
            intact_manager.get_all_specs())
        assert name not in kernel_installer.drop_dangling_kernel_specs(
            gone_manager.get_all_specs())
    finally:
        kernel_installer.remove_temporary_kernelspec(intact_root)
        kernel_installer.remove_temporary_kernelspec(gone_root)


# ----------------------------------------------------------------------
# prepare_environment
# ----------------------------------------------------------------------
def test_prepare_environment_remembered(monkeypatch, tmp_path):
    monkeypatch.setattr(kernel_installer, 'ensure_ipykernel',
                        lambda exe: None)
    installed = []
    monkeypatch.setattr(kernel_installer, 'install_user_kernelspec',
                        lambda exe, name, display_name=None:
                        installed.append((exe, name, display_name)) or 'dir')
    result = kernel_installer.prepare_environment('/venv/bin/python', 'myenv')
    assert installed == [('/venv/bin/python', 'myenv', 'myenv')]
    assert result == {
        'ok': True, 'python_executable': '/venv/bin/python', 'name': 'myenv',
        'kernel_name': 'myenv', 'display_name': 'myenv',
        'kernel_spec_manager': None, 'temporary_spec_dir': None,
    }


def test_prepare_environment_one_off(monkeypatch):
    monkeypatch.setattr(kernel_installer, 'ensure_ipykernel',
                        lambda exe: None)
    result = kernel_installer.prepare_environment(
        '/x/myenv/bin/python', env={'PYTHONPATH': '/src/OpenSesame'})
    try:
        # Nothing is registered in the user's kernel directory ...
        assert result['name'] is None
        assert result['kernel_spec_manager'] is not None
        assert os.path.isdir(result['temporary_spec_dir'])
        # ... but the kernel can be started through the temporary spec. Use a
        # real KernelManager here: merely resolving the spec through the
        # manager misses jupyter-client's special handling of the name
        # 'python', which redirects it to the installed 'python3' spec.
        from qtconsole.manager import QtKernelManager
        manager = QtKernelManager(
            kernel_name=result['kernel_name'],
            kernel_spec_manager=result['kernel_spec_manager'])
        assert manager.kernel_name == result['kernel_name']
        spec = manager.kernel_spec
        assert spec.resource_dir == os.path.join(
            result['temporary_spec_dir'], result['kernel_name'])
        assert spec.argv[0] == '/x/myenv/bin/python'
        assert spec.env == {'PYTHONPATH': '/src/OpenSesame'}
        assert result['display_name'] == 'myenv'
    finally:
        kernel_installer.remove_temporary_kernelspec(
            result['temporary_spec_dir'])


def test_existing_kernel_names_lists_installed_kernels():
    # ipykernel's own spec is always there (python3), so the list is not empty
    names = kernel_installer.existing_kernel_names()
    assert 'python3' in names
    assert shutil.which is not None  # (guard against a clobbered module)
