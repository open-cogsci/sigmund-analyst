"""This module implements the core logic for checking whether packages can
be updated through pip, and for building the update script that installs the
updates. This module is pure Python and does not depend on Qt.

The version of installed packages is determined through
`importlib.metadata`, and the latest available version is determined through
the PyPI JSON API. Note that this checks the environment of the currently
running interpreter, which is not necessarily the environment of the kernel
in which the update script is executed. Therefore, the update script should
use the interpreter of the application (see `UpdateController`), not that of
the kernel.
"""

import json
import logging
import shlex
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from importlib import metadata
from threading import Thread

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version

logger = logging.getLogger(__name__)

# The PyPI JSON API, see:
# - <https://docs.pypi.org/api/json-api/>
PYPI_JSON_URL = 'https://pypi.org/pypi/{name}/json'
DEFAULT_TIMEOUT = 10
PIP_FLAGS = '--upgrade --no-cache-dir --upgrade-strategy only-if-needed'


@dataclass(frozen=True)
class UpdateInfo:
    """Describes a single package that can be updated."""

    #: The canonical (PEP 503) name of the package
    pkg: str
    #: The currently installed version
    current: str
    #: The latest available version on PyPI
    latest: str


# The cached result of requires_break_system_packages()
_break_system_packages = None


def _parse_version(version):
    """Parses a version string, and returns None if the version is not a
    valid PEP 440 version.
    """
    if not version:
        return None
    try:
        return Version(version)
    except (InvalidVersion, TypeError):
        logger.warning(f'ignoring invalid version: {version}')
        return None


def _installed_versions():
    """Returns a dict that maps canonical (PEP 503) package names to the
    version of the package as installed in the current environment.
    """
    versions = {}
    for dist in metadata.distributions():
        try:
            name = dist.metadata['Name']
            version = dist.version
        except Exception as e:  # noqa: BLE001
            # Package metadata can be broken in various ways, and one broken
            # package should not abort the entire check
            logger.warning(f'failed to read package metadata: {e}')
            continue
        if name:
            versions[canonicalize_name(name)] = version
    return versions


def _fetch_releases(name, timeout=DEFAULT_TIMEOUT):
    """Fetches the releases of a package from the PyPI JSON API.

    Parameters
    ----------
    name : str
        The (canonical) name of the package.
    timeout : float
        The timeout of the request, in seconds.

    Returns
    -------
    dict
        A dict that maps version strings to a list of file dicts.
    """
    url = PYPI_JSON_URL.format(name=name)
    with urllib.request.urlopen(url, timeout=timeout) as response:
        data = json.loads(response.read().decode('utf-8'))
    return data.get('releases', {})


def latest_pypi_version(name, prereleases=False, timeout=DEFAULT_TIMEOUT):
    """Returns the latest version of a package on PyPI as a string, or None
    if the latest version could not be determined.

    Parameters
    ----------
    name : str
        The name of the package.
    prereleases : bool
        Indicates whether prereleases should be taken into account.
    timeout : float
        The timeout of the request, in seconds.
    """
    try:
        releases = _fetch_releases(name, timeout)
    except (urllib.error.URLError, OSError, ValueError) as e:
        logger.warning(f'failed to fetch PyPI info for {name}: {e}')
        return None
    latest = None
    for version_str, files in releases.items():
        version = _parse_version(version_str)
        if version is None:
            continue
        if version.is_prerelease and not prereleases:
            continue
        # Releases without files cannot be installed, and fully yanked
        # releases should not be installed either.
        if not files or all(file.get('yanked') for file in files):
            continue
        if latest is None or version > latest:
            latest = version
    return None if latest is None else str(latest)


def requires_break_system_packages():
    """Determines whether pip requires the `--break-system-packages` flag,
    which is the case on recent Debian and Ubuntu distributions. The result
    is cached, so that the (comparatively slow) probe is only performed once.
    """
    global _break_system_packages
    if _break_system_packages is not None:
        return _break_system_packages
    try:
        result = subprocess.run(
            [sys.executable, '-m', 'pip', 'install', '--help'],
            capture_output=True, text=True, timeout=DEFAULT_TIMEOUT,
            check=False)
        _break_system_packages = '--break-system-packages' in result.stdout
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f'failed to probe pip for --break-system-packages: {e}')
        _break_system_packages = False
    return _break_system_packages


def _quote_path(path):
    """Quotes a path so that it can be used as a command in the update
    script. This script is executed through IPython's `!` escape, which uses
    the system shell on Linux and Mac OS, and cmd.exe on Windows.
    """
    if sys.platform == 'win32':
        return f'"{path}"' if ' ' in path else path
    return shlex.quote(path)


def build_update_script(updates, prefix='!', python_executable=None,
                        pin_versions=True, break_system_packages=None):
    """Builds a script (str) that installs all package updates through pip,
    suitable for execution in an IPython console, or None if there are no
    updates.

    Parameters
    ----------
    updates : list
        A list of UpdateInfo objects.
    prefix : str
        The prefix for lines that should be executed as shell commands,
        which is '!' for IPython.
    python_executable : str, NoneType
        The path to the Python interpreter of the environment that should be
        updated. If None, plain `pip` is used, which may resolve to a
        different environment.
    pin_versions : bool
        Indicates whether the packages should be pinned to the exact latest
        version (recommended).
    break_system_packages : bool, NoneType
        Indicates whether the `--break-system-packages` flag should be added
        to the pip command. If None, this is auto-detected (and cached).
    """
    if not updates:
        return None
    if break_system_packages is None:
        break_system_packages = requires_break_system_packages()
    lines = ['# The following packages can be updated through pip:']
    for info in updates:
        lines.append(f'# - {info.pkg} from {info.current} to {info.latest}')
    if python_executable is None:
        pip_cmd = 'pip'
    else:
        pip_cmd = f'{_quote_path(python_executable)} -m pip'
    if pin_versions:
        reqs = ' '.join(f'{info.pkg}=={info.latest}' for info in updates)
    else:
        reqs = ' '.join(info.pkg for info in updates)
    cmd = f'{pip_cmd} install {reqs} {PIP_FLAGS}'
    if break_system_packages:
        cmd += ' --break-system-packages'
    lines.append(f'{prefix}{cmd}')
    return '\n'.join(lines)


class UpdateChecker:
    """Checks whether packages can be updated through pip."""

    def __init__(self, packages, prereleases=False, timeout=DEFAULT_TIMEOUT):
        """Constructor.

        Parameters
        ----------
        packages : list, str
            A list of package names, or a single package name. Names are
            canonicalized (PEP 503) and deduplicated.
        prereleases : bool
            Indicates whether prereleases should be taken into account.
        timeout : float
            The timeout of the PyPI requests, in seconds.
        """
        if isinstance(packages, str):
            packages = [packages]
        # dict.fromkeys() deduplicates while preserving order
        self.packages = list(
            dict.fromkeys(canonicalize_name(pkg) for pkg in packages))
        self.prereleases = prereleases
        self.timeout = timeout
        #: The updates (list of UpdateInfo) found by the last check()
        self.updates = []
        #: Whether pip requires --break-system-packages, as determined by the
        #: last check()
        self.break_system_packages = None
        #: The background thread started by check_async(), if any
        self.thread = None

    def check(self):
        """Checks whether any of the packages can be updated.

        Returns
        -------
        list
            A list of UpdateInfo objects for the packages that can be
            updated. The result is also stored in the `updates` attribute.
        """
        installed = _installed_versions()
        self.break_system_packages = requires_break_system_packages()
        updates = []
        for pkg in self.packages:
            current = installed.get(pkg)
            if current is None:
                logger.info(f'{pkg} is not installed, skipping')
                continue
            current_version = _parse_version(current)
            if current_version is None:
                logger.warning(
                    f'cannot parse installed version of {pkg}: {current}')
                continue
            latest = latest_pypi_version(
                pkg, prereleases=self.prereleases, timeout=self.timeout)
            if latest is None:
                continue
            latest_version = _parse_version(latest)
            if latest_version is None or latest_version <= current_version:
                continue
            logger.info(f'update available for {pkg}: '
                        f'{current_version} → {latest_version}')
            updates.append(UpdateInfo(
                pkg, str(current_version), str(latest_version)))
        self.updates = updates
        return updates

    def check_async(self, on_done, on_error=None):
        """Runs check() in a background (daemon) thread, so that the
        (comparatively slow) PyPI requests do not block the application.

        Parameters
        ----------
        on_done : callable
            A function that is called with the list of UpdateInfo objects
            when the check has completed.
        on_error : callable, optional
            A function that is called with the exception, if any, when the
            check failed. If no on_error is given, errors are logged.

        Returns
        -------
        Thread
            The background thread, which is also stored in the `thread`
            attribute.

        Notes
        -----
        The callbacks are called from the background thread! To deliver the
        result on the GUI thread, use `UpdateController` from the
        `pypi_updater.qt` module.
        """

        def target():
            try:
                updates = self.check()
            except Exception as e:  # noqa: BLE001
                # Any error during the check (e.g. a bug) is delivered to the
                # on_error callback, rather than crashing the thread
                logger.warning(f'update check failed: {e}')
                if on_error is not None:
                    try:
                        on_error(e)
                    except Exception:
                        logger.exception('error in on_error callback')
                return
            try:
                on_done(updates)
            except Exception:
                logger.exception('error in on_done callback')

        self.thread = Thread(target=target, name='pypi_updater', daemon=True)
        self.thread.start()
        return self.thread
