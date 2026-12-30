"""Tests for the pure execution-risk analyzers.

No test executes the submitted code. The expected results describe when the
risk gate asks for confirmation, not whether code is actually safe.
"""

import ast

import pytest

from pyqt_code_editor.components.sigmund_mcp_relay import execution_risk
from pyqt_code_editor.components.sigmund_mcp_relay.execution_risk import (
    RiskAssessment,
    assess_code,
    assess_jupyter,
    assess_python,
    assess_shell,
)


def rules(assessment):
    return {finding.rule for finding in assessment.findings}


def test_assessment_requires_confirmation_for_findings_or_uncertainty():
    assert not RiskAssessment().requires_confirmation
    assert RiskAssessment(
        findings=(execution_risk.RiskFinding('rule', 'message'),)
    ).requires_confirmation
    assert RiskAssessment(uncertain=True).requires_confirmation


@pytest.mark.parametrize('code', [
    '',
    'print("hello")',
    'x = 1\ny = x + 2',
    'print("rm -rf ~")  # shutil.rmtree("/tmp/x")',
    'import numpy as np\na = np.array([1, 2])\nprint(a.sum())',
    'def add(a, b):\n    return a + b',
    'values = [1, 2]\nvalues.remove(1)',
    'open("output.txt", "r").read()',
    'this is not valid python !',
    'def broken(:\n    pass',
])
def test_benign_python_does_not_require_confirmation(code):
    assessment = assess_python(code)
    assert not assessment.requires_confirmation, assessment


@pytest.mark.parametrize(('code', 'expected_rule'), [
    ('import shutil\nshutil.rmtree("/tmp/x")',
     'python-destructive-operation'),
    ('import shutil as s\ns.rmtree("/tmp/x")',
     'python-destructive-operation'),
    ('from shutil import rmtree as delete\ndelete("/tmp/x")',
     'python-destructive-operation'),
    ('import os\nos.remove("x")', 'python-destructive-operation'),
    ('from os import unlink as rm\nrm("x")',
     'python-destructive-operation'),
    ('import os\nos.rmdir("x")', 'python-destructive-operation'),
    ('from pathlib import Path\nPath("x").unlink()',
     'python-destructive-operation'),
    ('from pathlib import Path\np = Path("x")\np.rmdir()',
     'python-destructive-operation'),
    ('from pathlib import Path\np = Path("x")\np.replace("y")',
     'python-destructive-operation'),
    ('from pathlib import Path\nPath("x").write_text("new")',
     'python-file-write'),
    ('open("x", "w").write("new")', 'python-file-write'),
    ('open("x", mode="a").write("new")', 'python-file-write'),
    ('import os\nos.system("echo hi")', 'python-shell-execution'),
    ('import subprocess\nsubprocess.run(["echo", "hi"])',
     'python-process-execution'),
    ('from subprocess import Popen\nPopen(["echo"])',
     'python-process-execution'),
    ('eval("1 + 1")', 'python-dynamic-execution'),
    ('exec("x = 1")', 'python-dynamic-execution'),
    ('import importlib\nimportlib.import_module("os")',
     'python-dynamic-execution'),
])
def test_python_risky_operations_are_detected(code, expected_rule):
    assessment = assess_python(code)
    assert assessment.requires_confirmation
    assert expected_rule in rules(assessment)


def test_python_finding_has_line_number():
    assessment = assess_python('x = 1\nimport shutil\nshutil.rmtree("x")')
    finding = next(f for f in assessment.findings
                   if f.rule == 'python-destructive-operation')
    assert finding.line == 3
    assert 'shutil.rmtree' in finding.message


@pytest.mark.parametrize('code', [
    'x = getattr(obj, attribute_name)',
    'obj.__class__.__bases__',
    'from . import sibling',
    'from module import *',
    '(factory())()',
])
def test_uncertain_python_requires_confirmation(code):
    assessment = assess_python(code)
    assert assessment.requires_confirmation
    assert assessment.uncertain
    assert assessment.uncertainty_reasons


def test_dynamic_open_mode_is_uncertain():
    assessment = assess_python('open("x", mode).read()')
    assert assessment.uncertain


def test_analyzer_exception_fails_closed(monkeypatch):
    real_parse = ast.parse

    def broken(code, *args, **kwargs):
        if code == 'print(1)':
            raise RuntimeError('analyzer bug')
        return real_parse(code, *args, **kwargs)

    monkeypatch.setattr(execution_risk.ast, 'parse', broken)
    assessment = assess_python('print(1)')
    assert assessment.requires_confirmation
    assert assessment.uncertain
    assert 'analyzer bug' in assessment.uncertainty_reasons[0]


@pytest.mark.parametrize('command', [
    '',
    'echo hello',
    'pwd',
    'ls -la',
    'git status',
    'git diff',
    'git push origin feature',
    'echo hello 2>/dev/null',
    'echo hello 2>&1',
    'printf "rm -rf ~"',
])
def test_benign_shell_does_not_require_confirmation(command):
    assessment = assess_shell(command)
    assert not assessment.requires_confirmation, assessment


@pytest.mark.parametrize(('command', 'expected_rule'), [
    ('rm -rf ~', 'shell-destructive-command'),
    ('rm file.txt', 'shell-destructive-command'),
    ('echo before && rm -rf /tmp/x', 'shell-destructive-command'),
    ('echo before; rmdir /tmp/x', 'shell-destructive-command'),
    ('env FOO=bar rm -rf /tmp/x', 'shell-destructive-command'),
    ('FOO=bar rm -rf /tmp/x', 'shell-destructive-command'),
    ('/bin/rm -rf /tmp/x', 'shell-destructive-command'),
    ("bash -c 'rm -rf /tmp/x'", 'shell-destructive-command'),
    ('find . -delete', 'shell-destructive-find'),
    ('find . -exec rm {} +', 'shell-destructive-find'),
    ('sed -i s/a/b/ file.txt', 'shell-in-place-edit'),
    ('echo text | tee file.txt', 'shell-file-write'),
    ('cp -f source destination', 'shell-file-write'),
    ('git reset --hard', 'shell-destructive-git'),
    ('git rebase -i HEAD~2', 'shell-destructive-git'),
    ('git clean -fdx', 'shell-git-clean'),
    ('git push --force origin main', 'shell-force-push'),
    ('git push --force-with-lease origin main', 'shell-force-push'),
    ('git branch -D feature', 'shell-destructive-git'),
    ('echo text > output.txt', 'shell-redirection'),
    ('echo text >> output.txt', 'shell-redirection'),
    ('curl https://example.com', 'shell-network-access'),
])
def test_shell_risky_operations_are_detected(command, expected_rule):
    assessment = assess_shell(command)
    assert assessment.requires_confirmation, command
    assert expected_rule in rules(assessment), assessment


def test_nested_shell_command_is_detected():
    assessment = assess_shell('echo $(rm -rf /tmp/x)')
    assert 'shell-destructive-command' in rules(assessment)
    assert assessment.uncertain


@pytest.mark.parametrize('command', [
    'echo hi > ~/.bashrc',
    'cat ~/.ssh/id_rsa',
    'cat "$HOME/.aws/credentials"',
    'echo x > .env',
    'echo x > project/.envrc',
    'echo x > .git/config',
])
def test_sensitive_shell_paths_are_detected(command):
    assessment = assess_shell(command)
    assert 'shell-sensitive-path' in rules(assessment)


@pytest.mark.parametrize('command', [
    'echo $HOME',
    'echo ${VALUE:-default}',
    'echo {a,b}',
    'echo $((1 + 2))',
    'FOO=bar git status',
    'for x in a; do echo $x; done',
    'if true; then echo yes; fi',
    '(echo subshell)',
    'echo hi &',
    'echo `date`',
    'cat <(echo hi)',
    'eval "echo $HOME"',
    'xargs rm',
    'sudo rm -rf /tmp/x',
])
def test_dynamic_or_uncertain_shell_requires_confirmation(command):
    assessment = assess_shell(command)
    assert assessment.requires_confirmation, command
    assert assessment.uncertain, command


def test_shell_syntax_error_requires_confirmation():
    assessment = assess_shell('if true; then')
    assert assessment.requires_confirmation
    assert assessment.uncertain


def test_shell_line_continuation_requires_confirmation():
    assessment = assess_shell('echo hello \\\n rm -rf /tmp/x')
    assert assessment.requires_confirmation
    assert assessment.uncertain


def test_shell_analyzer_exception_fails_closed(monkeypatch):
    class BrokenParser:
        def parse(self, _source):
            raise RuntimeError('parser bug')

    monkeypatch.setattr(execution_risk, '_bash_parser', lambda: BrokenParser())
    assessment = assess_shell('echo hello')
    assert assessment.requires_confirmation
    assert assessment.uncertain
    assert 'parser bug' in assessment.uncertainty_reasons[0]


def test_jupyter_python_and_shell_segments():
    assessment = assess_jupyter(
        'import shutil\n'
        'shutil.rmtree("/tmp/python")\n'
        '!rm -rf /tmp/shell\n'
        'print("done")\n'
    )
    assert 'python-destructive-operation' in rules(assessment)
    assert 'shell-destructive-command' in rules(assessment)


def test_jupyter_bash_cell_magic():
    assessment = assess_jupyter('%%bash\necho before\nrm -rf /tmp/x\n')
    assert 'shell-destructive-command' in rules(assessment)


def test_jupyter_python_cell_magic():
    assessment = assess_jupyter('%%python\nimport os\nos.remove("x")\n')
    assert 'python-destructive-operation' in rules(assessment)


def test_jupyter_unknown_magic_requires_confirmation():
    assessment = assess_jupyter('%unknown_magic argument')
    assert assessment.requires_confirmation
    assert assessment.uncertain


def test_jupyter_run_magic_requires_confirmation():
    assessment = assess_jupyter('%run script.py')
    assert assessment.requires_confirmation
    assert assessment.uncertain


def test_assess_code_dispatches_and_rejects_unknown_language():
    assert not assess_code('print(1)', 'python').requires_confirmation
    assert assess_code('rm -rf /tmp/x', 'shell').requires_confirmation
    assert assess_code('print(1)', 'ruby').uncertain


def test_public_analyzer_does_not_mutate_input():
    code = 'import shutil\nshutil.rmtree("x")'
    before = ast.dump(ast.parse(code))
    assess_python(code)
    assert ast.dump(ast.parse(code)) == before
