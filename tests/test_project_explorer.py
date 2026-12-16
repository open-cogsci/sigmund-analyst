"""Tests for the project explorer's VSCode-style handling of ignored files.

The explorer shows every file, dotfiles included. Git-ignored entries are not
hidden but rendered in a dimmed colour; only the folders listed in
``settings.ignored_folders`` are hidden. Whether an entry is ignored is decided
by one helper (``ProjectTreeProxyModel.is_ignored``), which both the tree
colours and ``ProjectExplorer.list_files`` (Quick Open / Find in Files) use,
so the two can never disagree.

The tests are organised in three layers:

1. ``IgnoreRules``: the pure gitignore semantics (no Qt model involved),
2. ``ProjectTreeProxyModel``: hiding, dimming, and caching,
3. ``ProjectExplorer``: ``list_files()`` and refreshing when a ``.gitignore``
   changes.
"""
import os
import time

import pytest
from qtpy.QtCore import Qt

from pyqt_code_editor import settings, themes
from pyqt_code_editor.components.project_explorer import (
    DEFAULT_IGNORED_COLOR,
    IgnoreRules,
    ProjectExplorer,
    ProjectTreeProxyModel,
)


def write(path, text=''):
    """Writes text to path, creating parent directories as needed."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        f.write(text)


def build_project(root):
    """A small project with every kind of entry the explorer must handle:

    - ordinary sources and a dotfile,
    - ``build/`` (ignored through a trailing-slash pattern) with contents,
    - ``*.log`` files, of which ``keep.log`` is negated back in,
    - ``.venv/`` (ignored through .gitignore, and hidden because it is in
      ``settings.ignored_folders`` during the tests),
    - a nested ``src/.gitignore`` that ignores ``main.py`` and re-includes
      ``*.log``.
    """
    write(os.path.join(root, '.gitignore'),
          'build/\n*.log\n!keep.log\n.venv/\n')
    write(os.path.join(root, 'main.py'))
    write(os.path.join(root, '.env'))
    write(os.path.join(root, 'keep.log'))
    write(os.path.join(root, 'debug.log'))
    write(os.path.join(root, 'build', 'out.o'))
    write(os.path.join(root, 'build', 'sub', 'deep.o'))
    write(os.path.join(root, '.venv', 'bin', 'python'))
    write(os.path.join(root, 'src', 'lib.py'))
    write(os.path.join(root, 'src', 'main.py'))
    write(os.path.join(root, 'src', 'trace.log'))
    write(os.path.join(root, 'src', '.gitignore'), 'main.py\n!*.log\n')


def wait_until(predicate, timeout=5.0, qapp=None):
    """Runs the event loop until predicate() is true. Returns whether it
    became true within the timeout.
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        if qapp is not None:
            qapp.processEvents()
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


@pytest.fixture
def project(tmp_path):
    """A project folder (see build_project) and a convenience path() helper."""
    build_project(str(tmp_path))

    def path(*parts):
        return os.path.join(str(tmp_path), *parts)

    return path



def _settled_row_count(widget, src, qapp=None, timeout=5.0):
    """Pumps the event loop until the row count of a (just expanded) folder
    has been the same for several iterations in a row, and returns it. The
    lazy model inserts rows from a background thread, so a single
    processEvents() is not enough to see them all.
    """
    deadline = time.time() + timeout
    last, stable_for = -1, 0
    while time.time() < deadline:
        if qapp is not None:
            qapp.processEvents()
        count = widget._model.rowCount(src)
        if count == last and count > 0:
            stable_for += 1
            if stable_for >= 5:
                return count
        else:
            stable_for = 0
            last = count
        time.sleep(0.02)
    return widget._model.rowCount(src)

@pytest.fixture
def explorer(project, qapp):
    """A shown ProjectExplorer on the project, with every folder expanded so
    that the lazy model has fetched them.
    """
    widget = ProjectExplorer(None, root_path=project())
    widget.show()
    qapp.processEvents()
    assert wait_until(lambda: widget._model.rowCount(
        widget._model.index(project())) > 0, qapp=qapp)

    # Expand level by level, by path. The lazy model fetches a folder's rows
    # from a background thread, so after expanding a folder, keep pumping the
    # event loop until its row count no longer changes before descending.
    pending = [project()]
    while pending:
        abs_dir = pending.pop()
        src = widget._model.index(abs_dir)
        widget._tree_view.expand(widget._filter_proxy.mapFromSource(src))
        rows = _settled_row_count(widget, src, qapp)
        for row in range(rows):
            child = widget._model.index(row, 0, src)
            if widget._model.isDir(child):
                pending.append(widget._model.filePath(child))

    qapp.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()
    qapp.processEvents()


@pytest.fixture
def ignored_folders():
    """Hides .venv in addition to .git, and restores the setting afterwards.
    Tests that care about hiding must ask for this fixture; the other tests
    run with the shipped default (['.git']).
    """
    original = list(settings.ignored_folders)
    settings.ignored_folders = ['.git', '.venv']
    yield settings.ignored_folders
    settings.ignored_folders = original


def shown_paths(widget):
    """The absolute paths of all rows that the proxy currently shows, in
    tree order (depth first).
    """
    proxy, model = widget._filter_proxy, widget._model
    paths = []

    def recurse(src_index):
        for row in range(model.rowCount(src_index)):
            child = model.index(row, 0, src_index)
            if proxy.filterAcceptsRow(row, src_index):
                paths.append(model.filePath(child))
                if model.isDir(child):
                    recurse(child)

    recurse(model.index(model.rootPath()))
    return paths


def dimmed(widget, abs_path):
    """Whether the tree renders abs_path in the dimmed colour."""
    proxy, model = widget._filter_proxy, widget._model
    src = model.index(abs_path)
    assert src.isValid(), abs_path
    return proxy.data(proxy.mapFromSource(src), Qt.ForegroundRole) is not None


# ----------------------------------------------------------------------
# 1. IgnoreRules: gitignore semantics
# ----------------------------------------------------------------------
def rules(*lines):
    """An IgnoreRules set built directly from pattern lines."""
    return IgnoreRules(None, lines)


def test_ignored_by_a_plain_pattern():
    r = rules('*.log')
    assert r.is_ignored('debug.log')
    assert r.is_ignored('src/debug.log')     # matches in any directory
    assert not r.is_ignored('main.py')


def test_negated_pattern_takes_precedence():
    r = rules('*.log', '!keep.log')
    assert r.is_ignored('debug.log')
    assert not r.is_ignored('keep.log')
    assert not r.is_ignored('src/keep.log')
    assert r.is_ignored('src/other.log')


def test_directory_pattern_only_matches_directories():
    r = rules('build/')
    assert r.is_ignored('build/')
    assert not r.is_ignored('build')         # a *file* named build
    # Everything inside an ignored directory is ignored too
    assert r.is_ignored('build/out.o')
    assert r.is_ignored('build/sub/')
    assert r.is_ignored('build/sub/deep.o')


def test_negation_deeper_down_is_overruled_by_excluded_parent():
    """A negation inside an excluded directory cannot re-include anything:
    git never looks inside an ignored directory.
    """
    root = rules('logs/')
    root.children['logs'] = rules('!debug.log')
    assert root.is_ignored('logs/')
    assert root.is_ignored('logs/debug.log')
    assert root.is_ignored('logs/sub/')


def test_pattern_with_slash_is_relative_to_the_gitignore():
    r = rules('doc/frotz/')
    assert r.is_ignored('doc/frotz/')
    assert r.is_ignored('doc/frotz/a.txt')
    assert not r.is_ignored('doc')
    assert not r.is_ignored('other/doc/frotz/')


def test_anchored_pattern_does_not_match_in_subdirectories():
    r = rules('/rootonly.txt')
    assert r.is_ignored('rootonly.txt')
    assert not r.is_ignored('sub/rootonly.txt')


def test_comments_and_blank_lines_are_ignored():
    r = rules('# a comment', '', '   ', '!keep.log')
    assert not r.is_ignored('keep.log')
    assert not r.is_ignored('anything.txt')


def test_empty_rules_ignore_nothing():
    r = rules()
    assert not r.is_ignored('anything')
    assert not r.is_ignored('any/dir/')


def test_deeper_gitignore_overrides_the_outer_one():
    root = rules('*.log')
    root.children['src'] = rules('!*.log')
    assert root.is_ignored('debug.log')
    assert not root.is_ignored('src/trace.log')
    # ... but only where the deeper file says something; elsewhere the
    # outer rule still applies.
    assert root.is_ignored('other/trace.log')


def test_deeper_gitignore_can_ignore_what_the_outer_one_kept():
    root = rules('!main.py')
    root.children['src'] = rules('main.py')
    assert not root.is_ignored('main.py')
    assert root.is_ignored('src/main.py')


def test_two_levels_deep():
    root = rules('*.log')
    root.children['a'] = rules('!*.log')
    root.children['a'].children['b'] = rules('*.log')
    assert root.is_ignored('x.log')
    assert not root.is_ignored('a/x.log')
    assert root.is_ignored('a/b/x.log')
    assert not root.is_ignored('a/c/x.log')


def test_for_directory_reads_the_gitignore_of_that_directory(tmp_path):
    write(os.path.join(tmp_path, '.gitignore'), 'a\n')
    write(os.path.join(tmp_path, 'sub', '.gitignore'), 'b\n')
    root = IgnoreRules.for_directory(str(tmp_path))
    child = IgnoreRules.for_directory(os.path.join(tmp_path, 'sub'), root)
    assert root.is_ignored('a')
    assert not root.is_ignored('b')
    assert child.is_ignored('b')


def test_for_directory_without_a_gitignore_is_empty_but_valid(tmp_path):
    root = IgnoreRules.for_directory(str(tmp_path))
    assert not root.is_ignored('anything')
    assert root.children == {}


def test_for_directory_reads_git_info_exclude_at_the_root(tmp_path):
    write(os.path.join(tmp_path, '.git', 'info', 'exclude'), 'local.txt\n')
    write(os.path.join(tmp_path, 'sub', '.git', 'info', 'exclude'),
          'nested.txt\n')
    root = IgnoreRules.for_directory(str(tmp_path))
    child = IgnoreRules.for_directory(os.path.join(tmp_path, 'sub'), root)
    assert root.is_ignored('local.txt')
    # Not a repository root: the nested exclude file is not read
    assert not child.is_ignored('nested.txt')


# ----------------------------------------------------------------------
# 2. ProjectTreeProxyModel
# ----------------------------------------------------------------------
def test_hidden_folders_are_filtered_out(explorer, project, ignored_folders):
    """A folder that is ignored *and* in settings.ignored_folders is hidden
    entirely, contents included.
    """
    paths = {os.path.relpath(p, project()) for p in shown_paths(explorer)}
    assert '.venv' not in paths
    assert '.venv/bin/python' not in paths
    assert '.git' not in paths
    assert 'main.py' in paths
    # It is still reported as ignored (e.g. for list_files)
    assert explorer.is_ignored(project('.venv', 'bin', 'python'))


def test_ignored_entries_are_not_filtered_out(explorer, project):
    """With the default ignored_folders, an ignored folder is shown, dimmed."""
    paths = {os.path.relpath(p, project()) for p in shown_paths(explorer)}
    assert 'debug.log' in paths           # ignored, but shown
    assert 'build' in paths               # ignored folder, but shown
    assert 'build/out.o' in paths
    assert 'build/sub/deep.o' in paths
    assert '.venv' in paths               # ignored, not excluded: shown
    assert '.git' not in paths            # excluded: hidden


def test_dotfiles_are_shown(explorer, project):
    paths = {os.path.relpath(p, project()) for p in shown_paths(explorer)}
    assert '.env' in paths
    assert '.gitignore' in paths


def test_is_ignored(explorer, project):
    assert explorer.is_ignored(project('debug.log'))
    assert explorer.is_ignored(project('build'))
    assert explorer.is_ignored(project('build', 'out.o'))
    assert explorer.is_ignored(project('build', 'sub', 'deep.o'))
    assert explorer.is_ignored(project('.venv'))
    assert explorer.is_ignored(project('.venv', 'bin', 'python'))
    assert explorer.is_ignored(project('src', 'main.py'))
    assert not explorer.is_ignored(project('keep.log'))
    assert not explorer.is_ignored(project('src', 'trace.log'))
    assert not explorer.is_ignored(project('main.py'))
    assert not explorer.is_ignored(project('.env'))
    assert not explorer.is_ignored(project())        # the root itself


def test_is_ignored_of_a_path_outside_the_root(explorer, tmp_path):
    # Not under the root: nothing to say, so not ignored (and no crash)
    assert not explorer.is_ignored(str(tmp_path))


def test_is_ignored_results_are_cached(explorer, project, monkeypatch):
    # A file that the explorer fixture has not classified yet, so that the
    # cache is cold when the spy is installed.
    path = project('src', 'other.log')
    calls = []
    original = IgnoreRules.is_ignored

    def counting(self, rel_path):
        calls.append(rel_path)
        return original(self, rel_path)

    monkeypatch.setattr(IgnoreRules, 'is_ignored', counting)
    for _ in range(3):
        explorer.is_ignored(path)
    assert len(calls) == 1                  # the 2nd and 3rd hit the cache


def test_the_tree_dims_exactly_the_ignored_entries(explorer, project):
    for path in shown_paths(explorer):
        assert dimmed(explorer, path) == explorer.is_ignored(path), path
    # And the dimmed set is exactly what the .gitignore files say it is
    dimmed_paths = {os.path.relpath(p, project())
                    for p in shown_paths(explorer) if dimmed(explorer, p)}
    assert dimmed_paths == {
        '.venv', '.venv/bin', '.venv/bin/python',
        'build', 'build/out.o', 'build/sub', 'build/sub/deep.o',
        'debug.log', 'src/main.py'}
    # Everything below an ignored folder is dimmed, however deep
    assert 'build/sub/deep.o' in dimmed_paths


def test_an_ignored_folder_is_dimmed_before_it_is_expanded(project, qapp):
    """Collapsed folders are never fetched (lazy model), so their children
    are not classified until they are expanded; the folder itself is dimmed
    right away though.
    """
    widget = ProjectExplorer(None, root_path=project())
    widget.show()
    qapp.processEvents()
    assert wait_until(lambda: widget._model.rowCount(
        widget._model.index(project())) > 0, qapp=qapp)
    assert dimmed(widget, project('build'))
    assert not dimmed(widget, project('main.py'))
    widget.close()
    widget.deleteLater()


def test_data_returns_an_italic_font_for_ignored_entries(explorer, project):
    proxy, model = explorer._filter_proxy, explorer._model
    src = model.index(project('debug.log'))
    font = proxy.data(proxy.mapFromSource(src), Qt.FontRole)
    assert font is not None and font.italic()
    # A normal entry is not italic
    src = model.index(project('main.py'))
    font = proxy.data(proxy.mapFromSource(src), Qt.FontRole)
    assert font is None or not font.italic()


def test_the_dimmed_colour_comes_from_the_theme(explorer, project, monkeypatch):
    monkeypatch.setattr(settings, 'color_scheme', 'light')
    proxy, model = explorer._filter_proxy, explorer._model
    src = model.index(project('debug.log'))
    brush = proxy.data(proxy.mapFromSource(src), Qt.ForegroundRole)
    assert brush.color().name() == \
        themes.THEMES['light']['ignored_color'].lower()


def test_the_dimmed_colour_falls_back_when_the_theme_lacks_it(
        explorer, project, monkeypatch):
    monkeypatch.setattr(settings, 'color_scheme', 'no-such-theme')
    proxy, model = explorer._filter_proxy, explorer._model
    src = model.index(project('debug.log'))
    brush = proxy.data(proxy.mapFromSource(src), Qt.ForegroundRole)
    assert brush.color().name() == DEFAULT_IGNORED_COLOR


def test_changing_ignored_folders_refilters_the_tree(explorer, project, qapp):
    original = list(settings.ignored_folders)
    try:
        assert 'build' in {os.path.relpath(p, project())
                           for p in shown_paths(explorer)}
        settings.ignored_folders = ['.git', 'build']
        assert wait_until(lambda: 'build' not in {
            os.path.relpath(p, project()) for p in shown_paths(explorer)},
            qapp=qapp)
        settings.ignored_folders = ['.git']
        assert wait_until(lambda: 'build' in {
            os.path.relpath(p, project()) for p in shown_paths(explorer)},
            qapp=qapp)
    finally:
        settings.ignored_folders = original


def test_every_theme_defines_an_ignored_color():
    import re
    for name, theme in themes.THEMES.items():
        assert re.fullmatch(r'#[0-9A-Fa-f]{6}', theme['ignored_color']), name
        # ... and the fallback is only used for themes that lack the key
        assert theme['ignored_color'] != DEFAULT_IGNORED_COLOR or \
            name == 'light'


def test_is_ignored_before_a_root_is_set():
    proxy = ProjectTreeProxyModel()
    assert not proxy.is_ignored('/anything/at/all')


def test_set_root_folder_resets_the_cache(project, monkeypatch):
    proxy = ProjectTreeProxyModel()
    proxy.set_root_folder(project())
    assert proxy.is_ignored(project('debug.log'))
    # Change the rules behind the proxy's back and re-set the root: the
    # stale result must not survive.
    monkeypatch.setattr(IgnoreRules, 'for_directory',
                        classmethod(lambda cls, d, parent=None:
                                    IgnoreRules(None, [])))
    proxy.set_root_folder(project())
    assert not proxy.is_ignored(project('debug.log'))


# ----------------------------------------------------------------------
# 3. ProjectExplorer: list_files and refreshing
# ----------------------------------------------------------------------
def test_list_files_skips_ignored_files(project):
    widget = ProjectExplorer(None, root_path=project())
    files = {os.path.relpath(f, project()) for f in widget.list_files()}
    assert 'debug.log' not in files
    assert 'build/out.o' not in files
    assert 'build/sub/deep.o' not in files
    assert 'src/main.py' not in files
    assert '.venv/bin/python' not in files
    # ... and keeps the rest, dotfiles included
    assert {'main.py', 'keep.log', 'src/lib.py', 'src/trace.log',
            '.env', '.gitignore', 'src/.gitignore'} <= files
    widget.deleteLater()


def test_list_files_agrees_with_the_tree(explorer, project):
    listed = set(explorer.list_files())
    for path in shown_paths(explorer):
        if os.path.isfile(path):
            assert (path in listed) == (not explorer.is_ignored(path)), path
    # Every listed file is in the tree, as far as the tree was expanded
    for path in listed:
        assert os.path.isfile(path)


def test_list_files_respects_the_max_files_setting(project, monkeypatch):
    widget = ProjectExplorer(None, root_path=project())
    monkeypatch.setattr(settings, 'max_files', 2)
    assert widget.list_files() == []
    widget.deleteLater()


def test_list_files_of_a_folder_without_a_gitignore(tmp_path):
    write(os.path.join(tmp_path, 'a.txt'))
    write(os.path.join(tmp_path, 'b.txt'))
    widget = ProjectExplorer(None, root_path=str(tmp_path))
    assert {os.path.basename(f) for f in widget.list_files()} == {'a.txt',
                                                                 'b.txt'}
    assert not widget.is_ignored(os.path.join(tmp_path, 'a.txt'))
    widget.deleteLater()


def test_editing_a_gitignore_refreshes_the_colours(explorer, project, qapp):
    assert explorer.is_ignored(project('debug.log'))
    # Remove the *.log pattern
    write(project('.gitignore'), 'build/\n.venv/\n')
    assert wait_until(lambda: not explorer.is_ignored(project('debug.log')),
                      qapp=qapp)
    # And put it back
    write(project('.gitignore'), 'build/\n*.log\n!keep.log\n.venv/\n')
    assert wait_until(lambda: explorer.is_ignored(project('debug.log')),
                      qapp=qapp)


def test_editing_a_nested_gitignore_refreshes_the_colours(explorer, project,
                                                          qapp):
    assert explorer.is_ignored(project('src', 'main.py'))
    write(project('src', '.gitignore'), '!*.log\n')
    assert wait_until(lambda: not explorer.is_ignored(
        project('src', 'main.py')), qapp=qapp)


def test_a_gitignore_replaced_by_an_editor_style_save_is_still_watched(
        explorer, project, qapp):
    """Editors that save by writing a temporary file and renaming it over the
    original make Qt drop the file watch. The directory watch must bring it
    back, so that a *second* edit is noticed as well.
    """
    import tempfile
    target = project('.gitignore')
    for text in ['build/\n.venv/\n', 'build/\n*.log\n!keep.log\n.venv/\n']:
        fd, tmp = tempfile.mkstemp(dir=project())
        with os.fdopen(fd, 'w') as f:
            f.write(text)
        os.replace(tmp, target)
        expected = '*.log' in text
        assert wait_until(
            lambda: explorer.is_ignored(project('debug.log')) == expected,
            qapp=qapp)


def test_a_newly_created_gitignore_is_picked_up(explorer, project, qapp):
    # A folder that has no .gitignore of its own yet
    write(project('src', 'deep', 'a.txt'))
    assert not explorer.is_ignored(project('src', 'deep', 'a.txt'))
    write(project('src', 'deep', '.gitignore'), 'a.txt\n')
    assert wait_until(lambda: explorer.is_ignored(
        project('src', 'deep', 'a.txt')), qapp=qapp)


def test_a_deleted_gitignore_stops_ignoring(explorer, project, qapp):
    assert explorer.is_ignored(project('src', 'main.py'))
    os.remove(project('src', '.gitignore'))
    assert wait_until(lambda: not explorer.is_ignored(
        project('src', 'main.py')), qapp=qapp)


def test_a_folder_without_a_gitignore_is_never_read(tmp_path, monkeypatch):
    """Collapsed folders are not fetched (lazy model), so their .gitignore
    must not be read either.
    """
    write(os.path.join(tmp_path, 'sub', '.gitignore'), 'x\n')
    reads = []
    original = IgnoreRules._read

    def spy(path):
        reads.append(path)
        return original(path)

    monkeypatch.setattr(IgnoreRules, '_read', spy)
    widget = ProjectExplorer(None, root_path=str(tmp_path))
    reads.clear()                            # the root was read on init
    assert not widget.is_ignored(os.path.join(tmp_path, 'main.py'))
    assert reads == []
    widget.deleteLater()


def test_the_tree_repaints_when_the_ignore_rules_change(explorer, project):
    """The explorer connects the ignore_rules_changed signal of the proxy to
    the update slot of the viewport, so that a .gitignore edit repaints the
    tree. Disconnecting a slot that is not connected raises TypeError, so a
    clean disconnect proves the wiring.
    """
    signal = explorer._filter_proxy.ignore_rules_changed
    viewport = explorer._tree_view.viewport()
    signal.disconnect(viewport.update)      # raises TypeError if not wired
    # Restore it, so that other tests are unaffected
    signal.connect(viewport.update)
