"""Static, fail-closed risk assessment for agent-initiated code execution.

This is an accident-prevention tripwire, not a sandbox and not a proof that
code is safe. The analyzers never execute code and do not access the filesystem
or network. Unknown syntax and analyzer failures are reported as uncertain so
that callers can ask for confirmation instead of failing open.

Shell structure is parsed with tree-sitter-bash. The detection rules are
intentionally small and conservative; they are not a complete security model.
"""

from __future__ import annotations
import ast
from dataclasses import dataclass
from functools import lru_cache
import logging
import re
import shlex
from tree_sitter import Language, Node, Parser
import tree_sitter_bash
from ... import settings
from .recursive_delete import (
    recursive_delete_reason, recursive_delete_text_reason,
    recursive_git_delete_reason,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RiskFinding:
    """One reason that code should be reviewed before execution."""

    rule: str
    message: str
    line: int | None = None
    high_risk: bool = False


@dataclass(frozen=True, slots=True)
class RiskAssessment:
    """The result of inspecting code without executing it.

    High-risk recursive deletion always requires confirmation. Other findings
    and uncertainty require confirmation unless the hidden unsafe setting is
    enabled. Uncertainty means that the analyzer could not reliably understand
    the input, not that the input is known to be destructive.
    """

    findings: tuple[RiskFinding, ...] = ()
    uncertain: bool = False
    uncertainty_reasons: tuple[str, ...] = ()

    @property
    def requires_confirmation(self) -> bool:
        unsafe = settings.sigmund_mcp_relay_unsafe
        return (any(finding.high_risk for finding in self.findings)
                or (not unsafe and bool(self.findings))
                or (self.uncertain and not unsafe))

    @property
    def high_risk(self) -> bool:
        return any(finding.high_risk for finding in self.findings)

    def merge(self, other: RiskAssessment) -> RiskAssessment:
        return RiskAssessment(
            findings=self.findings + other.findings,
            uncertain=self.uncertain or other.uncertain,
            uncertainty_reasons=(
                self.uncertainty_reasons + other.uncertainty_reasons),
        )


EMPTY_ASSESSMENT = RiskAssessment()


def _uncertain(reason: str) -> RiskAssessment:
    return RiskAssessment(uncertain=True, uncertainty_reasons=(reason,))


def _line(node: ast.AST | Node) -> int | None:
    if isinstance(node, ast.AST):
        return getattr(node, 'lineno', None)
    point = node.start_point
    return (point.row if hasattr(point, 'row') else point[0]) + 1


def _finding(rule: str, message: str, node: ast.AST | Node,
             high_risk: bool = False) -> RiskFinding:
    return RiskFinding(
        rule=rule, message=message, line=_line(node), high_risk=high_risk)


def _deduplicate(findings: list[RiskFinding]) -> tuple[RiskFinding, ...]:
    return tuple(dict.fromkeys(findings))


def _deduplicate_reasons(reasons: list[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(reasons))


# ---------------------------------------------------------------------------
# Python
# ---------------------------------------------------------------------------

# Fully qualified calls whose direct invocation is review-worthy. The messages
# describe potential impact; some operations are safe with particular arguments.
_HIGH_PYTHON_CALL_RISKS = {
    'shutil.rmtree': ('python-destructive-operation',
                      'recursively deletes a directory tree'),
    'os.removedirs': ('python-destructive-operation',
                      'recursively deletes directories'),
    'distutils.dir_util.remove_tree': (
        'python-destructive-operation', 'recursively deletes a directory tree'),
    'setuptools._distutils.dir_util.remove_tree': (
        'python-destructive-operation', 'recursively deletes a directory tree'),
}

_PYTHON_CALL_RISKS = {
    **_HIGH_PYTHON_CALL_RISKS,
    'os.remove': ('python-destructive-operation', 'deletes a file'),
    'os.unlink': ('python-destructive-operation', 'deletes a file'),
    'os.rmdir': ('python-destructive-operation', 'deletes a directory'),
    'os.rename': ('python-destructive-operation',
                  'moves or overwrites a filesystem path'),
    'os.replace': ('python-destructive-operation',
                   'moves or overwrites a filesystem path'),
    'os.truncate': ('python-destructive-operation',
                    'truncates a file'),
    'os.chmod': ('python-metadata-change', 'changes file permissions'),
    'os.chown': ('python-metadata-change', 'changes file ownership'),
    'shutil.move': ('python-destructive-operation',
                    'moves or overwrites a filesystem path'),
    'shutil.copy': ('python-file-write', 'copies and may overwrite a file'),
    'shutil.copy2': ('python-file-write', 'copies and may overwrite a file'),
    'shutil.copyfile': ('python-file-write',
                        'copies and may overwrite a file'),
    'shutil.copytree': ('python-file-write',
                        'recursively copies and may overwrite a directory'),
    'pathlib.Path.unlink': ('python-destructive-operation', 'deletes a file'),
    'pathlib.Path.rmdir': ('python-destructive-operation',
                           'deletes a directory'),
    'pathlib.Path.rename': ('python-destructive-operation',
                            'moves or overwrites a filesystem path'),
    'pathlib.Path.replace': ('python-destructive-operation',
                             'moves or overwrites a filesystem path'),
    'pathlib.Path.write_text': ('python-file-write',
                                'writes or overwrites a file'),
    'pathlib.Path.write_bytes': ('python-file-write',
                                 'writes or overwrites a file'),
    'os.system': ('python-shell-execution', 'executes a shell command'),
    'os.popen': ('python-shell-execution', 'executes a shell command'),
    'subprocess.run': ('python-process-execution', 'executes another process'),
    'subprocess.Popen': ('python-process-execution', 'executes another process'),
    'subprocess.call': ('python-process-execution', 'executes another process'),
    'subprocess.check_call': ('python-process-execution',
                              'executes another process'),
    'subprocess.check_output': ('python-process-execution',
                                'executes another process'),
    'asyncio.create_subprocess_shell': (
        'python-shell-execution', 'executes a shell command'),
    'asyncio.create_subprocess_exec': (
        'python-process-execution', 'executes another process'),
    'pty.spawn': ('python-process-execution',
                  'starts an interactive process'),
    'eval': ('python-dynamic-execution', 'dynamically evaluates Python code'),
    'builtins.eval': ('python-dynamic-execution',
                      'dynamically evaluates Python code'),
    'exec': ('python-dynamic-execution', 'dynamically executes Python code'),
    'builtins.exec': ('python-dynamic-execution',
                      'dynamically executes Python code'),
    'compile': ('python-dynamic-execution', 'compiles dynamic Python code'),
    'builtins.compile': ('python-dynamic-execution',
                         'compiles dynamic Python code'),
    '__import__': ('python-dynamic-execution', 'dynamically imports a module'),
    'importlib.import_module': ('python-dynamic-execution',
                                'dynamically imports a module'),
    'importlib.reload': ('python-dynamic-execution',
                         'reloads and executes a module'),
}

_PATH_METHOD_RISKS = {
    'unlink': ('python-destructive-operation', 'deletes a file'),
    'rmdir': ('python-destructive-operation', 'deletes a directory'),
    'rename': ('python-destructive-operation',
               'moves or overwrites a filesystem path'),
    'replace': ('python-destructive-operation',
                'moves or overwrites a filesystem path'),
    'write_text': ('python-file-write', 'writes or overwrites a file'),
    'write_bytes': ('python-file-write', 'writes or overwrites a file'),
}

_DUNDER_NAMES = {
    '__builtins__', '__loader__', '__spec__', '__path__', '__dict__',
    '__class__', '__bases__', '__subclasses__', '__globals__', '__code__',
    '__closure__',
}


class _PythonAnalyzer(ast.NodeVisitor):
    """Collect direct risky calls and resolve straightforward import aliases."""

    def __init__(self, tree: ast.AST):
        self.findings: list[RiskFinding] = []
        self.uncertainty_reasons: list[str] = []
        self.aliases: dict[str, str] = {}
        self.path_names: set[str] = set()
        self._collect_imports(tree)

    def _collect_imports(self, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.aliases[alias.asname or alias.name.split('.')[0]] = (
                        alias.name if alias.asname else alias.name.split('.')[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level or not node.module:
                    self.uncertainty_reasons.append(
                        f'relative or unresolved import at line {node.lineno}')
                    continue
                for alias in node.names:
                    if alias.name == '*':
                        self.uncertainty_reasons.append(
                            f'wildcard import at line {node.lineno}')
                    else:
                        self.aliases[alias.asname or alias.name] = (
                            f'{node.module}.{alias.name}')

    def _dotted_name(self, node: ast.AST) -> str | None:
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            owner = self._dotted_name(node.value)
            return f'{owner}.{node.attr}' if owner else None
        return None

    def _is_path_value(self, node: ast.AST) -> bool:
        if isinstance(node, ast.Name):
            return node.id in self.path_names
        if isinstance(node, ast.Call):
            return self._dotted_name(node.func) in {'pathlib.Path', 'Path'}
        # Path / 'child' is another Path value.
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            return self._is_path_value(node.left)
        return False

    def _record_call_risk(self, name: str, node: ast.Call) -> None:
        rule, description = _PYTHON_CALL_RISKS[name]
        self.findings.append(_finding(
            rule, f'{name}() {description}', node,
            high_risk=name in _HIGH_PYTHON_CALL_RISKS))

    def _check_open_mode(self, node: ast.Call, owner: str) -> None:
        mode_node = node.args[1] if len(node.args) > 1 else None
        for keyword in node.keywords:
            if keyword.arg == 'mode':
                mode_node = keyword.value
        if mode_node is None:
            return
        if not isinstance(mode_node, ast.Constant) \
                or not isinstance(mode_node.value, str):
            self.uncertainty_reasons.append(
                f'dynamic file-open mode at line {node.lineno}')
            return
        if any(flag in mode_node.value for flag in 'wax+'):
            self.findings.append(_finding(
                'python-file-write',
                f'{owner} opens a file for writing or modification', node))

    def visit_Assign(self, node: ast.Assign) -> None:
        is_path = isinstance(node.value, ast.Call) and self._dotted_name(
            node.value.func) in {'pathlib.Path', 'Path'}
        for target in node.targets:
            if isinstance(target, ast.Name):
                if is_path:
                    self.path_names.add(target.id)
                else:
                    self.path_names.discard(target.id)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        if isinstance(node.target, ast.Name) and isinstance(node.value, ast.Call):
            if self._dotted_name(node.value.func) in {'pathlib.Path', 'Path'}:
                self.path_names.add(node.target.id)
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id in _DUNDER_NAMES:
            self.uncertainty_reasons.append(
                f'dunder access {node.id} at line {node.lineno}')
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr in _DUNDER_NAMES:
            self.uncertainty_reasons.append(
                f'dunder access {node.attr} at line {node.lineno}')
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        name = self._dotted_name(node.func)
        if name in _PYTHON_CALL_RISKS:
            self._record_call_risk(name, node)

        if isinstance(node.func, ast.Name) and node.func.id == 'open':
            self._check_open_mode(node, 'open()')
        elif isinstance(node.func, ast.Attribute):
            method = node.func.attr
            if self._is_path_value(node.func.value):
                if method in _PATH_METHOD_RISKS:
                    rule, description = _PATH_METHOD_RISKS[method]
                    self.findings.append(_finding(
                        rule, f'Path.{method}() {description}', node))
                elif method == 'open':
                    self._check_open_mode(node, 'Path.open()')
            elif method in _PATH_METHOD_RISKS and name is None:
                self.uncertainty_reasons.append(
                    f'unresolved .{method}() call at line {node.lineno}')

        if isinstance(node.func, ast.Name) and node.func.id == 'getattr' \
                and len(node.args) >= 2 \
                and not isinstance(node.args[1], ast.Constant):
            self.uncertainty_reasons.append(
                f'dynamic attribute access at line {node.lineno}')
        if not isinstance(node.func, (ast.Name, ast.Attribute)):
            self.uncertainty_reasons.append(
                f'dynamically computed call at line {node.lineno}')
        self.generic_visit(node)


def assess_python(code: str) -> RiskAssessment:
    """Assess ordinary Python source without executing it.

    Analysis is local to this cell. In a persistent Jupyter kernel, earlier
    cells can change the meaning of names, so a clean result is not a sandbox
    guarantee. Syntactically invalid Python returns no findings so the kernel
    can report the syntax error without an extra confirmation prompt.
    """
    try:
        tree = ast.parse(code)
        analyzer = _PythonAnalyzer(tree)
        analyzer.visit(tree)
    except (SyntaxError, ValueError):
        # Invalid Python cannot execute. Let the Jupyter kernel report the
        # syntax error normally instead of asking for risk confirmation.
        return EMPTY_ASSESSMENT
    except Exception as e:  # analyzer bugs must not result in automatic approval
        logger.exception('Python risk analyzer failed')
        return _uncertain(f'Python risk analyzer failed: {e}')
    reasons = _deduplicate_reasons(analyzer.uncertainty_reasons)
    return RiskAssessment(
        findings=_deduplicate(analyzer.findings),
        uncertain=bool(reasons),
        uncertainty_reasons=reasons,
    )


# ---------------------------------------------------------------------------
# Shell
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _bash_parser() -> Parser:
    language = Language(tree_sitter_bash.language())
    try:
        return Parser(language)
    except TypeError:  # compatibility with older tree-sitter releases
        parser = Parser()
        parser.set_language(language)
        return parser


def _node_text(node: Node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode(
        'utf-8', errors='replace')


def _walk(root: Node):
    """Iterative pre-order walk, avoiding recursion limits on large trees."""
    pending = [root]
    while pending:
        node = pending.pop()
        yield node
        pending.extend(reversed(node.children))


_DYNAMIC_SHELL_NODES = {
    'command_substitution': 'command substitution',
    'process_substitution': 'process substitution',
    'expansion': 'parameter expansion',
    'simple_expansion': 'variable expansion',
    'arithmetic_expansion': 'arithmetic expansion',
    'brace_expression': 'brace expansion',
    'ansi_c_string': 'ANSI-C quoting',
    'variable_assignment': 'environment assignment',
    'function_definition': 'function definition',
    'for_statement': 'loop',
    'c_style_for_statement': 'loop',
    'while_statement': 'loop',
    'if_statement': 'conditional',
    'case_statement': 'case statement',
    'subshell': 'subshell',
    'compound_statement': 'command group',
    'test_command': 'test expression',
    'heredoc_redirect': 'heredoc',
    'herestring_redirect': 'here-string',
}

_DESTRUCTIVE_SHELL_COMMANDS = {
    'rm', 'rmdir', 'unlink', 'shred', 'wipe', 'mkfs', 'fdisk', 'parted',
    'dd', 'truncate', 'chmod', 'chown', 'chgrp', 'mount', 'umount',
}

_SHELL_WRAPPERS = {
    'bash', 'sh', 'zsh', 'dash', 'ksh', 'env', 'command', 'builtin',
    'exec', 'eval', 'nohup', 'timeout', 'xargs', 'sudo', 'doas',
}

_SHELL_COMMANDS_WITH_VALUES = {
    '-u', '--unset', '-C', '--chdir', '-S', '--split-string',
    '-a', '--login', '-g', '--group', '-U', '--user',
    '-s', '--signal', '-k', '--kill-after',
}

_SENSITIVE_PARTS = {
    '.ssh', '.aws', '.gnupg', '.git-credentials', '.netrc', '.bashrc',
    '.zshrc', '.profile', '.env', '.envrc',
}


def _literal_word(node: Node, source: bytes) -> str | None:
    """Decode one shell word, returning None for dynamic/unsupported words."""
    if node.type == 'concatenation':
        # For example, {} in ``find ... -exec rm {} +`` and the parts of a
        # quoted/unquoted concatenation. Every part must be literal; an
        # expansion anywhere in the concatenation makes the word dynamic.
        text = _node_text(node, source)
        if re.search(r'(?<!\\)\{[^{}]*(?:,|\.\.)[^{}]*\}', text):
            return None  # brace expansion
        parts = [_literal_word(child, source) for child in node.children]
        if any(part is None for part in parts):
            return None
        return ''.join(parts)
    if node.type not in {'word', 'number', 'raw_string', 'string'}:
        return None
    try:
        decoded = shlex.split(_node_text(node, source), posix=True)
    except ValueError:
        return None
    return decoded[0] if len(decoded) == 1 else None


def _shell_command_name(node: Node, source: bytes) -> str | None:
    """Return a statically known command name, if one can be decoded."""
    name_node = node.child_by_field_name('name')
    if name_node is None or name_node.type != 'command_name':
        return None
    if len(name_node.children) != 1:
        return None
    return _literal_word(name_node.children[0], source)


def _shell_words(node: Node, source: bytes) -> tuple[str, list[str]] | None:
    """Return a literal command name and arguments, or None if dynamic."""
    name = _shell_command_name(node, source)
    if name is None:
        return None
    words: list[str] = []
    for child in node.children_by_field_name('argument'):
        word = _literal_word(child, source)
        if word is None:
            return None
        words.append(word)
    return name, words


def _unwrap_environment(name: str, args: list[str]) -> tuple[str, list[str], bool]:
    """Unwrap env and return (command, args, uncertain)."""
    if name.rsplit('/', 1)[-1] != 'env':
        return name, args, False
    index = 0
    uncertain = False
    while index < len(args):
        arg = args[index]
        if arg == '--':
            index += 1
            break
        if arg in {'-S', '--split-string'}:
            # Split-string parses a new command line using shell-like rules.
            uncertain = True
            index += 2
            continue
        if arg in _SHELL_COMMANDS_WITH_VALUES:
            index += 2
            continue
        if arg.startswith('-'):
            index += 1
            continue
        if re.match(r'^[A-Za-z_][A-Za-z0-9_]*=', arg):
            index += 1
            continue
        break
    if index >= len(args):
        return name, args, True
    return args[index], args[index + 1:], uncertain


def _unwrap_wrapper(name: str, args: list[str]) -> tuple[str, list[str], bool]:
    """Look through common wrappers without assuming unknown syntax is safe."""
    name, args, uncertain = _unwrap_environment(name, args)
    base = name.rsplit('/', 1)[-1]
    if base not in {'command', 'builtin', 'exec', 'nohup', 'timeout',
                    'sudo', 'doas'}:
        return name, args, uncertain or base in {'xargs', 'eval'}
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == '--':
            index += 1
            break
        if arg in _SHELL_COMMANDS_WITH_VALUES:
            index += 2
            continue
        if arg.startswith('-'):
            index += 1
            continue
        break
    if base == 'timeout' and index < len(args):
        # The first non-option is the duration.
        index += 1
    while index < len(args) and re.match(
            r'^[A-Za-z_][A-Za-z0-9_]*=', args[index]):
        index += 1
    if index >= len(args):
        return name, args, True
    return args[index], args[index + 1:], True


def _looks_sensitive_path(value: str) -> bool:
    normalized = value.replace('\\', '/')
    normalized = re.sub(r'^\$\{?HOME\}?', '~', normalized)
    normalized = normalized.replace('~', '/home/user')
    parts = [part for part in normalized.split('/') if part]
    for index, part in enumerate(parts):
        lower = part.lower()
        if lower in _SENSITIVE_PARTS or lower.startswith(('.env.', '.envrc.')):
            return True
        if lower == '.git' and index + 1 < len(parts) \
                and parts[index + 1].lower() in {
                    'config', 'config.worktree', 'hooks', 'credentials'}:
            return True
    return False


def _git_subcommand(args: list[str]) -> tuple[str, list[str]]:
    """Return the subcommand after common global Git options."""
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
        return arg, args[index + 1:]
    return '', []


def _assess_git(args: list[str], node: Node, findings: list[RiskFinding]) -> None:
    subcommand, subargs = _git_subcommand(args)
    if not subcommand:
        return
    recursive_reason = recursive_git_delete_reason(subcommand, subargs)
    if recursive_reason is not None:
        findings.append(_finding(
            'shell-recursive-delete', recursive_reason, node, high_risk=True))
    if subcommand in {'reset', 'rebase', 'filter-branch', 'filter-repo'}:
        findings.append(_finding(
            'shell-destructive-git',
            f'git {subcommand} can rewrite history or remove data', node))
    elif subcommand == 'clean' and any(
            arg.startswith('-') and 'f' in arg.lstrip('-') for arg in subargs):
        findings.append(_finding(
            'shell-git-clean', 'git clean removes untracked files', node))
    elif subcommand == 'push' and any(
            arg in {'--force', '-f', '--force-with-lease', '--mirror', '--delete'}
            or arg.startswith('--force-with-lease=') for arg in subargs):
        findings.append(_finding(
            'shell-force-push', 'git push may overwrite remote history or refs',
            node))
    elif subcommand in {'branch', 'tag'} and any(
            arg in {'-d', '-D', '--delete'} for arg in subargs):
        findings.append(_finding(
            'shell-destructive-git', f'git {subcommand} deletes a ref', node))
    elif subcommand == 'remote' and subargs[:1] in (['remove'], ['rm'], ['prune']):
        findings.append(_finding(
            'shell-destructive-git', 'git remote removes or prunes configuration',
            node))
    elif subcommand == 'reflog' and subargs[:1] in (['delete'], ['expire']):
        findings.append(_finding(
            'shell-destructive-git', 'git reflog deletes history entries', node))


def _assess_shell_command(node: Node, source: bytes, depth: int,
                          findings: list[RiskFinding],
                          uncertainties: list[str]) -> None:
    parsed = _shell_words(node, source)
    if parsed is None:
        command_name = _shell_command_name(node, source)
        if command_name is not None:
            reason = recursive_delete_text_reason(
                command_name, _node_text(node, source))
            if reason is not None:
                findings.append(_finding(
                    'shell-recursive-delete', reason, node, high_risk=True))
        uncertainties.append(
            f'command at line {_line(node)} has dynamic or unsupported syntax')
        return
    original_name, original_args = parsed
    name, args, wrapper_uncertain = _unwrap_wrapper(original_name, original_args)
    if wrapper_uncertain:
        uncertainties.append(
            f'wrapper {original_name!r} can change what executes')
    base = name.rsplit('/', 1)[-1]

    recursive_reason = recursive_delete_reason(name, args)
    if recursive_reason is not None:
        findings.append(_finding(
            'shell-recursive-delete', recursive_reason, node, high_risk=True))

    if base in _DESTRUCTIVE_SHELL_COMMANDS:
        findings.append(_finding(
            'shell-destructive-command',
            f'{base!r} can delete, overwrite, or change filesystem state', node))
    if base == 'find' and any(arg in {
            '-delete', '-exec', '-execdir', '-ok', '-okdir', '-fls',
            '-fprint', '-fprint0', '-fprintf'} for arg in args):
        findings.append(_finding(
            'shell-destructive-find',
            'find uses a deleting or command-executing predicate', node))
    if base == 'sed' and any(
            arg == '-i' or arg.startswith('-i') or arg == '--in-place'
            or arg.startswith('--in-place=') for arg in args):
        findings.append(_finding(
            'shell-in-place-edit', 'sed edits files in place', node))
    if base == 'tee':
        findings.append(_finding(
            'shell-file-write', 'tee writes or overwrites a file', node))
    if base in {'cp', 'mv'} and any(
            arg in {'-f', '--force'} for arg in args):
        findings.append(_finding(
            'shell-file-write', f'{base} is forced to overwrite files', node))
    if base == 'git':
        _assess_git(args, node, findings)
    if base in {'curl', 'wget'}:
        findings.append(_finding(
            'shell-network-access',
            f'{base} can access the network or transfer data', node))

    # Parse literal nested shell programs recursively. Other wrapper forms are
    # already marked uncertain above; do not mistake them for safe commands.
    if base in {'bash', 'sh', 'zsh', 'dash', 'ksh', 'eval'}:
        option = '-c' if base != 'eval' else None
        nested = None
        if option and option in args:
            index = args.index(option)
            if index + 1 < len(args):
                nested = args[index + 1]
        elif base == 'eval' and args:
            nested = args[-1]
        if nested is not None:
            nested_assessment = _assess_shell(nested, depth + 1)
            findings.extend(nested_assessment.findings)
            uncertainties.extend(nested_assessment.uncertainty_reasons)
        elif base != 'eval' or not args:
            uncertainties.append(f'{base} has no literal nested command')

    for arg in args:
        if _looks_sensitive_path(arg):
            findings.append(_finding(
                'shell-sensitive-path',
                f'command references sensitive path {arg!r}', node))


def _assess_shell(command: str, depth: int = 0) -> RiskAssessment:
    if depth > 8:
        return _uncertain('Nested shell commands are too deep to analyze')
    if len(command) > 1_000_000:
        return _uncertain('Shell command is too large to analyze safely')
    source = command.encode('utf-8')
    try:
        tree = _bash_parser().parse(source)
        if tree.root_node.has_error:
            return _uncertain('Shell command contains a syntax error')
        if '\\\n' in command or '\\\r\n' in command:
            return _uncertain('Shell line continuation needs review')

        findings: list[RiskFinding] = []
        uncertainties: list[str] = []
        for count, node in enumerate(_walk(tree.root_node), 1):
            if count > 20_000:
                uncertainties.append('Shell syntax tree is too large to analyze')
                break
            if node.type in _DYNAMIC_SHELL_NODES:
                uncertainties.append(
                    f'{_DYNAMIC_SHELL_NODES[node.type]} at line {_line(node)}')
            elif node.type == 'command':
                _assess_shell_command(
                    node, source, depth, findings, uncertainties)
            elif node.type == 'file_redirect':
                destination = node.child_by_field_name('destination')
                if destination is None:
                    uncertainties.append('Redirection has no analyzable target')
                    continue
                target = _literal_word(destination, source)
                if target is None:
                    uncertainties.append(
                        f'Dynamic redirection target at line {_line(node)}')
                    continue
                prefix = source[node.start_byte:destination.start_byte].decode(
                    'utf-8', errors='replace')
                operator = prefix.lstrip('0123456789').strip()
                is_write = not operator.startswith('<') \
                    or operator.startswith('<>')
                if is_write and target not in {
                        '/dev/null', '/dev/stdout', '/dev/stderr'} \
                        and not target.isdigit():
                    findings.append(_finding(
                        'shell-redirection',
                        f'shell redirection targets {target!r}', node))
                if _looks_sensitive_path(target):
                    findings.append(_finding(
                        'shell-sensitive-path',
                        f'redirection targets sensitive path {target!r}', node))
            elif node.type == '&':
                uncertainties.append('background execution')
    except Exception as e:  # analyzer failures must fail closed
        logger.exception('Shell risk analyzer failed')
        return _uncertain(f'Shell risk analyzer failed: {e}')
    reasons = _deduplicate_reasons(uncertainties)
    return RiskAssessment(
        findings=_deduplicate(findings),
        uncertain=bool(reasons),
        uncertainty_reasons=reasons,
    )


def assess_shell(command: str) -> RiskAssessment:
    """Assess a POSIX-like shell command using tree-sitter-bash.

    The parser recognizes Bash syntax. Other shell dialects and dynamic
    constructs are treated as uncertain rather than assumed safe.
    """
    return _assess_shell(command)


# ---------------------------------------------------------------------------
# Jupyter
# ---------------------------------------------------------------------------

_SHELL_CELL_MAGICS = {'bash', 'sh', 'shell', 'script'}
_PYTHON_CELL_MAGICS = {'python', 'python2', 'python3'}
_SAFE_LINE_MAGICS = {
    'matplotlib', 'precision', 'time', 'timeit', 'who', 'whos', 'ls',
    'pwd', 'history', 'notebook', 'connect_info', 'quickref',
}
_RISKY_LINE_MAGICS = {
    'run', 'pycat', 'load', 'loadpy', 'edit', 'env', 'system', 'pip',
    'conda', 'install', 'load_ext', 'autoreload', 'cd',
}


def assess_jupyter(code: str) -> RiskAssessment:
    """Assess a Jupyter cell, including ``!`` commands and shell magics.

    This uses conservative line-oriented extraction rather than executing
    IPython's transformers. Unknown magics and ambiguous cells are uncertain.
    """
    assessment = EMPTY_ASSESSMENT
    python_lines: list[str] = []
    lines = code.splitlines(keepends=True)
    cell_kind: str | None = None
    cell_body: list[str] = []

    def flush_cell() -> None:
        nonlocal assessment, cell_body
        if not cell_body:
            return
        body = ''.join(cell_body)
        if cell_kind == 'shell':
            assessment = assessment.merge(assess_shell(body))
        elif cell_kind == 'python':
            assessment = assessment.merge(assess_python(body))
        cell_body = []

    for line in lines:
        stripped = line.lstrip()
        if cell_kind is not None:
            # A cell magic consumes the remainder of the cell.
            cell_body.append(line)
            continue
        if stripped.startswith('%%'):
            flush_cell()
            magic = stripped[2:].split(None, 1)[0].strip().lower()
            if magic in _SHELL_CELL_MAGICS:
                cell_kind = 'shell'
            elif magic in _PYTHON_CELL_MAGICS:
                cell_kind = 'python'
            else:
                assessment = assessment.merge(_uncertain(
                    f'unsupported cell magic %%{magic}'))
                cell_kind = 'python'  # still inspect the body for direct risks
            continue
        if stripped.startswith('!'):
            assessment = assessment.merge(assess_shell(stripped[1:].strip()))
            continue
        if stripped.startswith('%'):
            magic = stripped[1:].split(None, 1)[0].strip().lower()
            if magic in _RISKY_LINE_MAGICS:
                assessment = assessment.merge(_uncertain(
                    f'IPython line magic %{magic} can execute or modify code'))
            elif magic not in _SAFE_LINE_MAGICS:
                assessment = assessment.merge(_uncertain(
                    f'unsupported IPython line magic %{magic}'))
            continue
        python_lines.append(line)

    flush_cell()
    if python_lines:
        assessment = assessment.merge(assess_python(''.join(python_lines)))
    return assessment


def assess_code(code: str, language: str) -> RiskAssessment:
    """Dispatch to the appropriate analyzer, failing closed on errors."""
    try:
        if language == 'python':
            return assess_jupyter(code)
        if language in {'shell', 'bash', 'sh'}:
            return assess_shell(code)
        return _uncertain(f'Unsupported execution language: {language}')
    except Exception as e:  # never turn an analyzer bug into automatic approval
        logger.exception('Risk assessment failed for %s code', language)
        return _uncertain(f'Risk analyzer failed: {e}')


__all__ = [
    'EMPTY_ASSESSMENT', 'RiskAssessment', 'RiskFinding', 'assess_code',
    'assess_jupyter', 'assess_python', 'assess_shell',
]
