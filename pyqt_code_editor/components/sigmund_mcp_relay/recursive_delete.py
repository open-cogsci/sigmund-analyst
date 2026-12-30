"""Option-aware recognition of common recursive deletion commands.

Only literal argument vectors are inspected; nothing is executed and no
filesystem access occurs. ``None`` means the operation is outside this
high-risk category, not that it is safe in general.
"""

from __future__ import annotations

from collections.abc import Sequence
import re
import shlex


def _base(command: str) -> str:
    return command.rsplit('/', 1)[-1]


def has_option(args: Sequence[str], short: str = '',
               long: Sequence[str] = ()) -> bool:
    """Check options before ``--``, including clustered short options."""
    for arg in args:
        if arg == '--':
            break
        if arg in long or any(arg.startswith(option + '=') for option in long):
            return True
        if (short and arg.startswith('-') and not arg.startswith('--')
                and len(arg) > 1
                and any(flag in arg[1:] for flag in short)):
            return True
    return False


def is_dry_run(args: Sequence[str]) -> bool:
    return has_option(args, short='n', long=('--dry-run',))


def is_force(args: Sequence[str]) -> bool:
    return has_option(args, short='f', long=('--force',))


def _after_options(args: Sequence[str], value_options: set[str]) -> list[str]:
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == '--':
            index += 1
            break
        if arg in value_options:
            index += 2
            continue
        if any(arg.startswith(option + '=') for option in value_options
               if option.startswith('--')):
            index += 1
            continue
        if arg.startswith('-'):
            index += 1
            continue
        break
    return list(args[index:])


def _git_subcommand(args: Sequence[str]) -> tuple[str, list[str]]:
    value_options = {
        '-C', '-c', '--git-dir', '--work-tree', '--namespace', '--exec-path',
    }
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == '--':
            index += 1
            break
        if arg in value_options:
            index += 2
            continue
        if any(arg.startswith(option + '=') for option in value_options):
            index += 1
            continue
        if arg.startswith('-'):
            index += 1
            continue
        return arg, list(args[index + 1:])
    return '', []


def recursive_git_delete_reason(subcommand: str,
                                args: Sequence[str]) -> str | None:
    """Return a reason for common Git operations that recursively delete data."""
    if is_dry_run(args):
        return None
    if subcommand == 'clean':
        # -f alone removes files; -d additionally recurses into untracked
        # directories. -x/-X can also remove ignored local data.
        if is_force(args) and has_option(
                args, short='d', long=('--directories',)):
            return 'git clean recursively removes untracked directories'
    elif subcommand == 'rm':
        # --cached changes only the index, not the working tree.
        if (has_option(args, short='r', long=('--recursive',))
                and not has_option(args, long=('--cached',))):
            return 'git rm recursively removes tracked files from the working tree'
    elif subcommand == 'worktree' and args[:1] in (['remove'], ['rm']):
        if is_force(args[1:]):
            return 'git worktree remove --force removes an entire worktree'
    return None


_RSYNC_DELETE_OPTIONS = (
    '--delete', '--delete-before', '--delete-during', '--delete-delay',
    '--delete-after', '--delete-excluded', '--delete-missing-args', '--del',
)


def _is_python_interpreter(command: str) -> bool:
    base = _base(command)
    return base in {'python', 'ipython'} or bool(
        re.fullmatch(r'python\d+(?:\.\d+)*', base))


def _venv_clear_reason(command: str, args: Sequence[str]) -> str | None:
    base = _base(command)
    if _is_python_interpreter(command):
        for index, arg in enumerate(args[:-1]):
            if arg == '-m' and args[index + 1] in {'venv', 'virtualenv'}:
                if has_option(args[index + 2:], long=('--clear',)):
                    return (f'{base} -m {args[index + 1]} --clear deletes '
                            'the environment directory')
        return None
    if base == 'uv':
        for index, arg in enumerate(args):
            if arg == 'venv' and has_option(
                    args[index + 1:], short='c', long=('--clear',)):
                return 'uv venv --clear deletes the target environment directory'
        return None
    if base == 'virtualenv' and has_option(args, long=('--clear',)):
        return 'virtualenv --clear deletes the target environment directory'
    return None


def _nested_shell_command(command: str, args: Sequence[str]) -> list[str] | None:
    base = _base(command)
    if base in {'bash', 'sh', 'zsh', 'dash', 'ksh'} and '-c' in args:
        index = args.index('-c')
        if index + 1 >= len(args):
            return None
        try:
            return shlex.split(args[index + 1])
        except ValueError:
            return None
    if base == 'eval' and args:
        try:
            return shlex.split(args[-1])
        except ValueError:
            return None
    return None


def _unwrap_for_nested_command(command: str, args: Sequence[str]) -> tuple[str, list[str]]:
    """Unwrap common wrappers when inspecting find/xargs operands."""
    base = _base(command)
    value_options = {
        '-u', '--unset', '-C', '--chdir', '-S', '--split-string',
        '-g', '--group', '-U', '--user', '-h', '--host', '-p', '--prompt',
        '-D', '--chdir', '-R', '--chroot', '-T', '--command-timeout',
        '-s', '--signal', '-k', '--kill-after',
    }
    if base == 'timeout':
        remaining = _after_options(args, value_options)
        # timeout's first non-option argument is its duration.
        return ((remaining[1], remaining[2:]) if len(remaining) > 1
                else (command, list(args)))
    if base not in {'env', 'command', 'builtin', 'nohup', 'sudo', 'doas'}:
        return command, list(args)
    remaining = _after_options(args, value_options)
    while remaining and re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', remaining[0]):
        remaining = remaining[1:]
    return (remaining[0], remaining[1:]) if remaining else (command, list(args))


def _find_command_is_destructive(command: Sequence[str], depth: int) -> bool:
    """Whether a command run by find deletes its recursively supplied paths."""
    if not command or depth > 8:
        return False
    name, args = _unwrap_for_nested_command(command[0], command[1:])
    base = _base(name)
    # find supplies every matching path recursively, so even plain
    # `find ... -exec rm {} +` is a bulk recursive deletion without `-r`.
    if base in {'rm', 'rmdir'}:
        return True
    nested = _nested_shell_command(name, args)
    if nested is not None:
        return _find_command_is_destructive(nested, depth + 1)
    if recursive_delete_reason(name, args, depth + 1) is not None:
        return True
    if base == 'git':
        subcommand, subargs = _git_subcommand(args)
        return recursive_git_delete_reason(subcommand, subargs) is not None
    return False


def _find_has_destructive_predicate(args: Sequence[str], depth: int) -> bool:
    predicates = {'-exec', '-execdir', '-ok', '-okdir'}
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == '-delete':
            return True
        if arg not in predicates:
            index += 1
            continue
        # Find predicates consume a command up to their terminator. Skipping
        # that span prevents an ordinary argument such as `echo -delete` from
        # being mistaken for find's own deletion predicate.
        index += 1
        command = []
        while index < len(args) and args[index] not in {';', '+'}:
            command.append(args[index])
            index += 1
        if _find_command_is_destructive(command, depth + 1):
            return True
        index += 1
    return False


_XARGS_VALUE_OPTIONS = {
    '-I', '--replace', '-n', '--max-args', '-a', '--arg-file',
    '-d', '--delimiter', '-E', '--eof', '-L', '--max-lines',
    '-P', '--max-procs', '-s', '--max-chars',
}


def _xargs_command(args: Sequence[str]) -> tuple[str | None, list[str]]:
    remaining = _after_options(args, _XARGS_VALUE_OPTIONS)
    return (remaining[0], remaining[1:]) if remaining else (None, [])


def recursive_delete_reason(command: str, args: Sequence[str],
                            depth: int = 0) -> str | None:
    """Return why a literal command is a common recursive-delete operation."""
    if depth > 8:
        return 'nested deletion command is too deep to analyze'
    base = _base(command)
    if base == 'rm' and has_option(args, short='rR', long=('--recursive',)):
        return 'rm recursively deletes directories and their contents'
    if base == 'rmdir' and has_option(args, short='p', long=('--parents',)):
        return 'rmdir --parents removes the directory and its ancestors'
    if base == 'find' and _find_has_destructive_predicate(args, depth):
        return 'find recursively deletes files or executes a destructive command'
    if base == 'xargs':
        nested_command, nested_args = _xargs_command(args)
        if nested_command is not None:
            nested_base = _base(nested_command)
            if nested_base in {'rm', 'rmdir'}:
                # Runtime input determines how many paths are deleted.
                return f'xargs {nested_base} deletes every runtime-supplied path'
            reason = recursive_delete_reason(nested_command, nested_args, depth + 1)
            if reason is not None:
                return f'xargs: {reason}'
            if nested_base == 'git':
                subcommand, subargs = _git_subcommand(nested_args)
                reason = recursive_git_delete_reason(subcommand, subargs)
                if reason is not None:
                    return f'xargs: {reason}'
    if base == 'rsync' and not is_dry_run(args) and has_option(
            args, long=_RSYNC_DELETE_OPTIONS):
        return 'rsync --delete removes destination files absent from the source'
    return _venv_clear_reason(command, args)


def recursive_delete_text_reason(command: str, source: str,
                                 depth: int = 0) -> str | None:
    """Conservative fallback for a known command with dynamic arguments.

    The normal analyzer uses literal argument vectors. When those cannot be
    decoded, this checks only the command name and option-like text; it never
    treats an arbitrary command substitution as a literal command. A match
    still requires confirmation because the exact runtime operands are unknown.
    """
    if depth > 8:
        return 'nested deletion command is too deep to analyze'
    base = _base(command)
    try:
        words = shlex.split(source)
    except ValueError:
        words = source.split()
    if base in {'env', 'command', 'builtin', 'nohup', 'timeout', 'sudo', 'doas'}:
        nested_name, nested_args = _unwrap_for_nested_command(command, words[1:])
        if nested_name != command:
            return recursive_delete_text_reason(
                nested_name, shlex.join([nested_name, *nested_args]), depth + 1)
    if base == 'git':
        subcommand, subargs = _git_subcommand(words[1:])
        reason = recursive_git_delete_reason(subcommand, subargs)
        if reason is not None:
            return f'{reason}; its targets are dynamic'
    if base == 'rm' and has_option(
            words[1:], short='rR', long=('--recursive',)):
        return 'rm recursively deletes directories; its targets are dynamic'
    if base == 'rmdir' and has_option(
            words[1:], short='p', long=('--parents',)):
        return 'rmdir removes ancestors; its targets are dynamic'
    if base == 'find' and any(
            word == '-delete' or word in {'-exec', '-execdir', '-ok', '-okdir'}
            for word in words[1:]):
        return 'find has a recursive deletion predicate; its operands are dynamic'
    if base == 'xargs' and any(
            word in {'rm', 'rmdir'} or word.endswith('/rm')
            or word.endswith('/rmdir') for word in words[1:]):
        return 'xargs invokes recursive deletion with dynamic runtime targets'
    if base == 'rsync' and not is_dry_run(words[1:]) and has_option(
            words[1:], long=_RSYNC_DELETE_OPTIONS):
        return 'rsync deletes destination files; its paths are dynamic'
    return None


__all__ = [
    'has_option', 'is_dry_run', 'is_force', 'recursive_delete_reason',
    'recursive_delete_text_reason', 'recursive_git_delete_reason',
]
