"""Starting a Jupyter kernel from a Python executable that the user picked
from disk, without a kernelspec for it (yet).

This is the engine behind the Jupyter console's "Select Python executable"
menu entry and the MCP server's ``start_python_kernel`` tool. It is pure
Python (no Qt), so that it can run on a worker thread while the GUI stays
responsive, and so that it can be tested without a QApplication.

Two situations are distinguished:

- A *remembered* environment has a name. Its kernelspec is installed into
  the user's kernel directory (``~/.local/share/jupyter/kernels/<name>``)
  with ``python -m ipykernel install``, so that it shows up in the kernel
  menu from then on, like any environment installed with ipykernel.
- A *one-off* environment has no name. Nothing is written to the user's
  kernel directory; the kernelspec goes into a temporary directory that the
  console tab deletes again when it is closed.

Either way, ``ipykernel`` must be importable in the target environment before
the kernel can be started, and it may not be: the environment may have been
created with ``uv``, in which case there is no ``pip`` to install it with. So
``ensure_ipykernel`` first checks whether ``ipykernel`` is importable, and
only installs it if it is not, using ``pip`` if the environment has it and
``uv pip`` otherwise.

Why not build the kernel command directly and skip the kernelspec? Because
``jupyter_client``'s ``KernelManager`` (8.x) always derives the launch
command from a kernelspec; there is no ``kernel_cmd`` override anymore. The
kernelspec is the only way to tell it which interpreter to run.
"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile

from jupyter_client.kernelspec import KernelSpecManager

from .kernel_spec_manager import HomeAwareKernelSpecManager

logger = logging.getLogger(__name__)

# The pattern that jupyter_client uses to validate kernelspec names
# (jupyter_client.kernelspec._is_valid_kernel_name). Names are looked up
# case-insensitively, so only lower case is allowed here.
KERNEL_NAME_PATTERN = r'[a-z0-9._-]+'
KERNEL_NAME_DESCRIPTION = (
    'letters, digits, dots, hyphens and underscores (lower case only)'
)
# How long to wait for the target interpreter to answer whether it has
# ipykernel. A slow (network) filesystem or a cold start should still fit.
MODULE_CHECK_TIMEOUT = 30  # seconds
# Installing ipykernel downloads packages, which can take minutes on a slow
# connection; this is generous rather than forever.
INSTALL_TIMEOUT = 15 * 60  # seconds
# The import check runs in the target environment. ``find_spec`` is used
# instead of a plain import, because importing ipykernel has side effects
# (and is slower than necessary for a yes/no question).
_FIND_MODULE_CODE = (
    'import importlib.util, sys; '
    'sys.exit(0 if importlib.util.find_spec(%r) else 1)'
)


# Interpreter names that jupyter_client replaces with the interpreter of the
# running process when it starts a kernel (KernelManager.format_kernel_cmd),
# so a kernelspec that uses one of them always points at an interpreter that
# exists.
BARE_PYTHON_NAMES = frozenset(
    ['python', 'python%i' % sys.version_info[0],
     'python%i.%i' % sys.version_info[:2]])


class KernelSetupError(Exception):
    """An environment could not be prepared for use as a kernel.

    The message is meant to be shown to the user as is, so it explains what
    was attempted and why it failed.
    """


# ----------------------------------------------------------------------
# Validation
# ----------------------------------------------------------------------
def validate_kernel_name(name, existing_names=()):
    """Return None if ``name`` is usable as a kernelspec name, or a message
    explaining why it is not.

    ``existing_names`` are kernelspec names that are already taken; names are
    compared case-insensitively, because that is how jupyter_client looks
    them up.
    """
    if not name or not name.strip():
        return 'Please enter a name for the environment.'
    name = name.strip()
    if name.lower() != name or not re.fullmatch(KERNEL_NAME_PATTERN, name):
        return (f'A kernel name may only contain {KERNEL_NAME_DESCRIPTION}, '
                f'not {name!r}.')
    if name.lower() in {existing.lower() for existing in existing_names}:
        return (f'An environment named {name!r} already exists. '
                'Please choose another name.')
    return None


def python_executable_filter():
    """The file-type filter for the "Select Python executable" dialog.

    The common names are listed so that the dialog can highlight them, but
    the second line allows any file, because a Python executable can have
    any name (e.g. a symlink, or a wrapper script).
    """
    return 'Python executable (python python3 python3.* python.exe pypy3);;All files (*)'


def is_python_executable(path):
    """A cheap, conservative check that ``path`` could be a Python
    executable: an existing regular file (symlinks are followed).
    """
    return bool(path) and os.path.isfile(path)


# ----------------------------------------------------------------------
# Inspecting the target environment
# ----------------------------------------------------------------------
def _run(argv, timeout):
    """Run ``argv`` and return the CompletedProcess, with stderr captured
    and never raising on a non-zero exit code.
    """
    logger.debug('Running: %s', argv)
    return subprocess.run(
        argv,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )


def _timeout_message(argv, timeout):
    return (f'The command {" ".join(argv)!r} did not finish within '
            f'{timeout} seconds.')


def has_module(python_executable, module, timeout=MODULE_CHECK_TIMEOUT):
    """Whether ``module`` can be found by the interpreter at
    ``python_executable``.
    """
    code = _FIND_MODULE_CODE % module
    argv = [python_executable, '-c', code]
    try:
        result = _run(argv, timeout)
    except subprocess.TimeoutExpired:
        raise KernelSetupError(
            f'Could not check whether {module!r} is installed in the '
            f'environment of {python_executable!r}: '
            f'{_timeout_message(argv, timeout)}') from None
    except OSError as e:
        raise KernelSetupError(
            f'Could not run {python_executable!r}: {e}') from None
    if result.returncode not in (0, 1):
        # 0 = found, 1 = not found; anything else means the interpreter
        # itself failed, e.g. it is not a Python interpreter at all.
        detail = (result.stderr or result.stdout or '').strip()
        raise KernelSetupError(
            f'Could not check whether {module!r} is installed in the '
            f'environment of {python_executable!r}. '
            f'The interpreter exited with status {result.returncode}'
            + (f':\n{detail}' if detail else '.')) from None
    return result.returncode == 0


def _install_command(python_executable, use_uv):
    """The argv that installs ipykernel into the environment of
    ``python_executable``: with pip when the environment has pip, else with
    ``uv pip`` (an environment created with ``uv venv`` has no pip).
    """
    if use_uv:
        return ['uv', 'pip', 'install', '--python', python_executable,
                'ipykernel']
    return [python_executable, '-m', 'pip', 'install', 'ipykernel']


def ensure_ipykernel(python_executable):
    """Make sure that ``ipykernel`` is importable in the environment of
    ``python_executable``, installing it if it is not.

    Uses the environment's own ``pip`` when it has one, and ``uv pip``
    otherwise. Raises KernelSetupError when neither is possible (for
    example, for an externally managed system Python, which pip refuses to
    modify without ``--break-system-packages``; that flag is deliberately
    not passed).
    """
    if has_module(python_executable, 'ipykernel'):
        logger.info('ipykernel is already installed in %s', python_executable)
        return
    logger.info('Installing ipykernel into %s', python_executable)
    use_uv = not has_module(python_executable, 'pip')
    if use_uv and shutil.which('uv') is None:
        raise KernelSetupError(
            f'ipykernel is not installed in the environment of '
            f'{python_executable!r}, and it cannot be installed automatically: '
            'the environment has no pip, and uv was not found on the search '
            'path. Install ipykernel in the environment yourself (for '
            'example with `uv pip install ipykernel`) and try again.')
    argv = _install_command(python_executable, use_uv)
    try:
        result = _run(argv, INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise KernelSetupError(
            f'ipykernel could not be installed into the environment of '
            f'{python_executable!r}: {_timeout_message(argv, INSTALL_TIMEOUT)}'
        ) from None
    except OSError as e:
        raise KernelSetupError(
            f'ipykernel could not be installed into the environment of '
            f'{python_executable!r}: {e}') from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or '').strip()
        raise KernelSetupError(
            f'ipykernel could not be installed into the environment of '
            f'{python_executable!r} ({" ".join(argv)} exited with status '
            f'{result.returncode})' + (f':\n{detail}' if detail else '.')) from None
    # Trust, but verify: the install command may succeed without making the
    # module importable (e.g. when it installed into another interpreter).
    if not has_module(python_executable, 'ipykernel'):
        raise KernelSetupError(
            f'ipykernel was installed with {" ".join(argv)}, but it is still '
            f'not importable by {python_executable!r}. The command may have '
            'installed it into a different environment.')


# ----------------------------------------------------------------------
# Kernelspecs
# ----------------------------------------------------------------------
def _kernelspec_dict(python_executable, display_name, env=None):
    """The kernelspec for ``python_executable``, with the same shape as the
    one that ``python -m ipykernel install`` writes.

    ``env`` is an optional dict of environment variables that the kernel
    process is started with (the kernelspec's ``env`` field). jupyter_client
    merges it over a copy of the environment of the launching process, so
    values given here win over the launcher's. Because the kernelspec is
    re-read on every (re)start of the kernel, the environment is applied to
    restarted kernels as well.
    """
    spec = {
        'argv': [
            python_executable,
            '-Xfrozen_modules=off',
            '-m',
            'ipykernel_launcher',
            '-f',
            '{connection_file}',
        ],
        'display_name': display_name,
        'language': 'python',
        'metadata': {
            'debugger': True,
            'supported_encryption': ['curve'],
        },
        'kernel_protocol_version': '5.5',
    }
    if env:
        spec['env'] = dict(env)
    return spec


def install_user_kernelspec(python_executable, name, display_name=None):
    """Install a kernelspec named ``name`` for ``python_executable`` in the
    user's kernel directory, through ``python -m ipykernel install`` run by
    the target interpreter itself (so that the spec refers to that exact
    interpreter). Returns the directory of the installed kernelspec.

    The target interpreter must have ipykernel installed (see
    ``ensure_ipykernel``).
    """
    display_name = display_name or name
    argv = [python_executable, '-m', 'ipykernel', 'install', '--user',
            '--name', name, '--display-name', display_name]
    try:
        result = _run(argv, INSTALL_TIMEOUT)
    except subprocess.TimeoutExpired:
        raise KernelSetupError(
            f'The kernel {name!r} could not be registered: '
            f'{_timeout_message(argv, INSTALL_TIMEOUT)}') from None
    except OSError as e:
        raise KernelSetupError(
            f'The kernel {name!r} could not be registered: {e}') from None
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or '').strip()
        raise KernelSetupError(
            f'The kernel {name!r} could not be registered (the command '
            f'exited with status {result.returncode})'
            + (f':\n{detail}' if detail else '.')) from None
    spec_dir = os.path.join(
        KernelSpecManager().user_kernel_dir, name)
    if not os.path.isfile(os.path.join(spec_dir, 'kernel.json')):
        raise KernelSetupError(
            f'The kernel {name!r} was registered, but no kernelspec was '
            f'found at {spec_dir!r}.')
    return spec_dir


def write_temporary_kernelspec(python_executable, display_name=None, env=None):
    """Write a kernelspec for ``python_executable`` into a fresh temporary
    directory, and return ``(spec_dir, kernel_name, manager)`` where
    ``manager`` is a KernelSpecManager that resolves ``kernel_name`` to this
    directory.

    ``env`` is an optional dict of environment variables for the kernel
    process (see ``_kernelspec_dict``).

    The caller removes ``spec_dir`` when the kernel is no longer needed.
    Nothing is written to the user's kernel directory, so the environment is
    not remembered.
    """
    spec_dir_root = tempfile.mkdtemp(prefix='sigmund-kernelspec-')
    # A kernelspec directory holds a kernel.json and is named after the
    # kernel. Do not use 'python' here: KernelManager treats that as an alias
    # for its native 'python3' kernel and resolves the installed spec instead
    # of this private one, silently dropping our interpreter and environment.
    kernel_name = 'sigmund-one-off'
    spec_dir = os.path.join(spec_dir_root, kernel_name)
    os.makedirs(spec_dir)
    spec = _kernelspec_dict(python_executable, display_name or python_executable,
                            env=env)
    with open(os.path.join(spec_dir, 'kernel.json'), 'w',
              encoding='utf-8') as fd:
        json.dump(spec, fd, indent=1)
    manager = HomeAwareKernelSpecManager()
    # Searched first, so that it wins from any installed kernelspec with the
    # same name.
    manager.kernel_dirs = [spec_dir_root] + list(manager.kernel_dirs)
    return spec_dir_root, kernel_name, manager


def remove_temporary_kernelspec(spec_dir_root):
    """Remove a temporary kernelspec directory; ignores errors, because the
    directory may already be gone (e.g. /tmp was cleaned)."""
    if spec_dir_root:
        shutil.rmtree(spec_dir_root, ignore_errors=True)


def prepare_environment(python_executable, name=None, env=None):
    """Prepare the environment of ``python_executable`` for use as a kernel:
    install ipykernel if it is missing, then make a kernelspec available.

    With a ``name``, the environment is remembered: its kernelspec is
    installed in the user's kernel directory. Without one, the kernelspec
    is written to a temporary directory (which the caller removes through
    ``remove_temporary_kernelspec`` when the kernel is shut down).

    ``env`` is an optional dict of environment variables that the kernel
    process is started with; it is only used for a one-off environment (see
    ``write_temporary_kernelspec``).

    Returns a dict with the information needed to start a console tab:

    - ``python_executable``: the interpreter that was given;
    - ``name``: the name, or None;
    - ``kernel_name``: the name of the kernelspec to start;
    - ``display_name``: a label for the tab;
    - ``kernel_spec_manager``: the manager that resolves ``kernel_name``
      (None means: the installed kernelspecs, i.e. the default manager);
    - ``temporary_spec_dir``: the temporary kernelspec directory, or None.

    Raises KernelSetupError when the environment cannot be prepared.
    """
    ensure_ipykernel(python_executable)
    if name is not None:
        install_user_kernelspec(python_executable, name, display_name=name)
        return {
            'ok': True,
            'python_executable': python_executable,
            'name': name,
            'kernel_name': name,
            'display_name': name,
            'kernel_spec_manager': None,
            'temporary_spec_dir': None,
        }
    display_name = describe_executable(python_executable)
    spec_dir_root, kernel_name, manager = write_temporary_kernelspec(
        python_executable, display_name=display_name, env=env)
    return {
        'ok': True,
        'python_executable': python_executable,
        'name': None,
        'kernel_name': kernel_name,
        'display_name': display_name,
        'kernel_spec_manager': manager,
        'temporary_spec_dir': spec_dir_root,
    }


# ----------------------------------------------------------------------
# Dangling kernelspecs
# ----------------------------------------------------------------------
def missing_kernel_executable(spec):
    """The executable that kernelspec ``spec`` launches, if it no longer
    exists on this system; None when the kernel can still be started.

    ``spec`` is a kernelspec dict, as in ``get_all_specs()[name]['spec']``.
    A kernelspec for a Python environment names that environment's
    interpreter; when the environment is removed, the spec is left behind
    ("dangling") and starting the kernel fails. Specs whose command cannot
    be judged here are counted as intact: a template that jupyter_client
    fills in when the kernel starts, or a spec that leaves launching to a
    provisioner.
    """
    argv = (spec or {}).get('argv') or []
    if not argv or not argv[0] or '{' in argv[0]:
        return None
    if (spec.get('metadata') or {}).get('kernel_provisioner'):
        return None
    executable = argv[0]
    if executable in BARE_PYTHON_NAMES:
        return None
    if os.sep in executable or (os.altsep and os.altsep in executable):
        return None if os.path.isfile(executable) else executable
    # A bare command name: it must be on the search path
    return None if shutil.which(executable) else executable


def drop_dangling_kernel_specs(specs):
    """``{name: spec}`` as returned by ``KernelSpecManager.get_all_specs()``,
    without the specs whose kernel no longer exists (see
    ``missing_kernel_executable``), in the original order. Each dropped spec
    is logged, together with the folder whose deletion stops the warning.
    """
    intact = {}
    for name, entry in specs.items():
        missing = missing_kernel_executable(entry['spec'])
        if missing is None:
            intact[name] = entry
        else:
            logger.warning(
                'Ignoring kernelspec %r: %r no longer exists, so the kernel '
                'cannot be started (its environment was probably removed). '
                'Delete %r to stop this warning.',
                name, missing, entry.get('resource_dir'))
    return intact


# ----------------------------------------------------------------------
# Naming and resolving
# ----------------------------------------------------------------------
def describe_executable(python_executable):
    """A short human-readable label for a Python executable: the folder that
    it is in (``~/.venvs/foo/bin/python`` -> ``foo``), falling back to the
    full path. Used as the title of a one-off console tab.
    """
    path = os.path.abspath(python_executable)
    folder = os.path.basename(os.path.dirname(path))
    # .../bin/python and .../Scripts/python.exe are the normal layouts; the
    # environment's name is one level up.
    if folder in ('bin', 'Scripts') and os.path.dirname(path) != path:
        folder = os.path.basename(os.path.dirname(os.path.dirname(path)))
    return folder or path


def existing_kernel_names(kernel_spec_manager=None):
    """The names of all installed kernelspecs."""
    manager = kernel_spec_manager or HomeAwareKernelSpecManager()
    return list(manager.get_all_specs().keys())


def resolve_python_kernel(name_or_python_executable, kernel_names=(),
                          base_directory=None):
    """Decide what ``name_or_python_executable`` refers to, returning
    ``(kind, value)``:

    - ``('kernel', name)``: an installed kernelspec, by name or by display
      name;
    - ``('executable', path)``: a Python executable, by path (absolute, or
      relative to ``base_directory``) or by bare file name on the search
      path;
    - ``(None, None)``: neither.

    Kernelspec names win over executables, so that a kernelspec named like a
    file in the project folder is still started as the kernel it is.
    """
    target = (name_or_python_executable or '').strip()
    if not target:
        return None, None
    specs = _python_specs(kernel_names)
    if target in specs:
        return 'kernel', target
    # Display names are what the user sees in the menu, so accept them too.
    for name, spec in specs.items():
        if spec.get('display_name') == target:
            return 'kernel', name
    # A path, absolute or relative to the base directory (the project
    # folder), wins over a command of the same name on the search path:
    # a file that the user points at is what they mean.
    path = target
    if not os.path.isabs(path) and base_directory:
        path = os.path.join(base_directory, target)
    if is_python_executable(path):
        return 'executable', os.path.abspath(path)
    # A bare name on the search path (e.g. 'python3.12')
    if os.path.basename(target) == target and os.sep not in target:
        found = shutil.which(target)
        if found:
            return 'executable', os.path.abspath(found)
    return None, None


def _python_specs(kernel_names):
    """``{name: spec_dict}`` for the given kernels, which is either a
    mapping (as returned by ``get_all_specs``, where each value has a
    ``spec`` key) or an iterable of names.
    """
    if hasattr(kernel_names, 'items'):
        items = kernel_names.items()
    else:
        items = ((name, None) for name in kernel_names)
    specs = {}
    for name, value in items:
        if value is None:
            specs[name] = {}
        elif isinstance(value, dict) and 'spec' in value:
            specs[name] = value['spec']
        else:
            specs[name] = value
    return specs
