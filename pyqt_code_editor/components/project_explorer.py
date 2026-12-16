import os
import shutil
import logging
from qtpy.QtWidgets import (
    QDockWidget,
    QTreeView,
    QFileDialog,
    QMenu,
    QMessageBox,
    QInputDialog,
    QWidget,
    QVBoxLayout,
    QShortcut
)
from qtpy.QtCore import Qt, QDir, QModelIndex, QSortFilterProxyModel, \
    QFileSystemWatcher, QUrl, Signal
from qtpy.QtWidgets import QFileSystemModel
from qtpy.QtGui import QBrush, QColor, QDesktopServices, QFont, QKeySequence
from pathspec import GitIgnoreSpec
from .. import settings, themes

logger = logging.getLogger(__name__)

# Colour for git-ignored entries, used when the active theme does not define
# 'ignored_color'.
DEFAULT_IGNORED_COLOR = '#808080'


class LazyQFileSystemModel(QFileSystemModel):
    """A QFileSystemModel that only fetches children for 'expanded' paths.
    This prevents eagerly creating inotify watchers for large, collapsed directories.
    """
    def __init__(self, parent=None):
        super().__init__(parent)
        self._expanded_paths = set()

    def setRootPath(self, root):
        idx = super().setRootPath(root)
        # Ensure the root path is always considered expanded
        if root:
            self._expanded_paths.add(root)
            # Force a fetch so we see the root directory contents
            if idx.isValid() and super().canFetchMore(idx):
                super().fetchMore(idx)
        return idx

    def notify_path_expanded(self, path):
        self._expanded_paths.add(path)
        # Manually trigger fetch
        index = self.index(path)
        if super().canFetchMore(index):
            super().fetchMore(index)

    def notify_path_collapsed(self, path):
        if path in self._expanded_paths:
            self._expanded_paths.remove(path)

    def canFetchMore(self, index):
        if not index.isValid():
            return super().canFetchMore(index)
        path = self.filePath(index)
        # Only allow fetch if path is in expanded set
        if path in self._expanded_paths:
            return super().canFetchMore(index)
        return False

    def fetchMore(self, index):
        if not index.isValid():
            return super().fetchMore(index)
        path = self.filePath(index)
        # Only do the actual fetch for expanded paths
        if path in self._expanded_paths:
            return super().fetchMore(index)


class IgnoreRules:
    """The gitignore patterns that apply to the contents of one directory:
    the patterns from <dir>/.gitignore (plus .git/info/exclude at the root of
    the tree), combined with those of the parent directory. Deeper patterns
    take precedence over shallower ones, as in git.
    """
    def __init__(self, parent=None, lines=()):
        self.parent = parent
        self.children = {}
        self.spec = GitIgnoreSpec.from_lines(lines)

    @classmethod
    def for_directory(cls, directory, parent=None):
        """Reads <directory>/.gitignore (if any) and returns the IgnoreRules
        for it. The result is an empty rule set when there is no .gitignore,
        so it can be cached either way.
        """
        lines = []
        if parent is None:
            # The top of the tree may be a repository root, whose
            # .git/info/exclude file is honoured by git as well.
            lines += cls._read(os.path.join(directory, '.git', 'info', 'exclude'))
        lines += cls._read(os.path.join(directory, '.gitignore'))
        return cls(parent, lines)

    @staticmethod
    def _read(path):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                return f.read().splitlines()
        except OSError:
            return []

    def match(self, rel_path):
        """Returns True if rel_path (relative to this directory, '/'-separated,
        with a trailing '/' for directories) matches these rules.
        """
        return self.spec.check_file(rel_path).include is True

    def is_ignored(self, rel_path):
        """Returns True if rel_path (relative to the root of the rule chain,
        '/'-separated, with a trailing '/' for directories) is ignored by git
        rules. Must be called on the root rule set.

        A path is ignored when any of its ancestor directories is ignored
        (git never re-includes the contents of an excluded directory), or
        when the deepest .gitignore that matches it excludes it. Deeper
        .gitignore files thus take precedence over shallower ones.
        """
        parts = rel_path.split('/')
        if rel_path.endswith('/'):
            parts.pop()
        rule_sets = [self]
        for part in parts[:-1]:
            deeper = rule_sets[-1].children.get(part)
            if deeper is None:
                break
            rule_sets.append(deeper)

        def ignored(prefix):
            """The git verdict for 'prefix' (a '/'-joined path prefix, with a
            trailing '/' for directories): the deepest rule set that matches
            it decides.
            """
            verdict = None
            for depth, rules in enumerate(rule_sets):
                suffix = '/'.join(prefix[depth:])
                include = rules.spec.check_file(suffix).include
                if include is not None:
                    verdict = include
            return verdict is True

        # An ignored ancestor directory makes everything below it ignored.
        for i in range(1, len(parts)):
            if ignored(parts[:i] + ['']):
                return True
        return ignored(parts + ([''] if rel_path.endswith('/') else []))


class ProjectTreeProxyModel(QSortFilterProxyModel):
    """A proxy model that

    - hides folders listed in settings.ignored_folders (the analogue of
      VSCode's files.exclude), and
    - renders git-ignored files and folders in a dimmed colour instead of
      hiding them.

    Ignore rules are read lazily: a directory's .gitignore is parsed the first
    time a child of that directory is classified, so collapsed folders are
    never read. Parsed ignore files are watched; when one changes, the caches
    are cleared and ignore_rules_changed is emitted so that the view repaints.

    The proxy also forwards hasChildren/fetchMore to the source model so that
    folders can be expanded through the proxy.
    """
    ignore_rules_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.root_folder = None
        self._rules = None               # IgnoreRules of the root folder
        self._rules_cache = {}           # abs directory -> IgnoreRules
        self._ignored_cache = {}         # rel_path -> bool
        self._watcher = QFileSystemWatcher(self)
        self._watcher.fileChanged.connect(self._on_ignore_file_changed)
        self._watcher.directoryChanged.connect(self._on_directory_changed)
        # The filter depends on settings.ignored_folders, so re-filter when
        # the setting changes.
        settings.setting_changed.connect(self._on_setting_changed)

    def _on_setting_changed(self, name, value):
        if name == 'ignored_folders':
            self.invalidateFilter()

    # ---------------------------------------------------------------------
    # Ignore rules
    # ---------------------------------------------------------------------

    def set_root_folder(self, folder):
        """Sets the folder that ignore rules are resolved against, and resets
        all cached rules and results.
        """
        self.root_folder = folder
        self._rules_cache.clear()
        if folder:
            self._rules = IgnoreRules.for_directory(folder)
            self._rules_cache[folder] = self._rules
            self._watch_ignore_files(folder)
        self._clear_results()

    def _watch_ignore_files(self, directory):
        """Watches the ignore files in a directory that has them, and the
        directory itself: Qt drops a file watch when the file is replaced (as
        editors that write to a temporary file and rename it do), whereas a
        directory watch survives that and lets us re-register the file.
        Directories without ignore files are not watched, to avoid creating a
        watcher for every folder of a large tree.
        """
        paths = [
            os.path.join(directory, name)
            for name in ('.gitignore', os.path.join('.git', 'info', 'exclude'))
        ]
        existing = [p for p in paths if os.path.isfile(p)]
        if not existing:
            return
        if directory not in self._watcher.directories():
            self._watcher.addPath(directory)
        for path in existing:
            if path not in self._watcher.files():
                self._watcher.addPath(path)

    def _clear_results(self):
        """Forgets all cached ignore results. The filter does not depend on
        the ignore rules (ignored entries are shown, not hidden), so nothing
        needs to be re-filtered; the view only needs to repaint.
        """
        self._ignored_cache.clear()
        self.ignore_rules_changed.emit()

    def _on_ignore_file_changed(self, path):
        logger.info(f'{path} changed; refreshing ignore rules')
        self.set_root_folder(self.root_folder)

    def _on_directory_changed(self, path):
        # A .gitignore may have been created, replaced, or removed. Re-register
        # the file watch (Qt drops it when the file is replaced), and refresh
        # if this directory's rules have been read before.
        if not os.path.isdir(path):
            return
        gitignore = os.path.join(path, '.gitignore')
        if os.path.isfile(gitignore) and gitignore not in self._watcher.files():
            self._watcher.addPath(gitignore)
        if path in self._rules_cache:
            self.set_root_folder(self.root_folder)

    def _rel_path(self, abs_path, is_dir):
        """Returns the path relative to the root folder, using '/' as the
        separator, with a trailing '/' for directories.
        """
        rel = os.path.relpath(abs_path, self.root_folder).replace(os.sep, '/')
        return rel + '/' if is_dir else rel

    def _rules_for_directory(self, abs_dir):
        """Returns the IgnoreRules for abs_dir, reading its .gitignore the
        first time it is needed.
        """
        rules = self._rules_cache.get(abs_dir)
        if rules is None:
            parent = self._rules_for_directory(os.path.dirname(abs_dir)) \
                if abs_dir != self.root_folder else None
            rules = IgnoreRules.for_directory(abs_dir, parent)
            self._rules_cache[abs_dir] = rules
            self._watch_ignore_files(abs_dir)
            if parent is not None:
                parent.children[os.path.basename(abs_dir)] = rules
        return rules

    def is_ignored(self, abs_path):
        """Returns True if abs_path is ignored by git rules: a .gitignore
        pattern matches it, or an ancestor directory is ignored. Results are
        cached, because the view queries the colours on every repaint.
        """
        if self._rules is None or abs_path == self.root_folder:
            return False
        is_dir = os.path.isdir(abs_path)
        rel_path = self._rel_path(abs_path, is_dir)
        try:
            return self._ignored_cache[rel_path]
        except KeyError:
            pass
        # Make sure the .gitignore files of all parent directories have been
        # read, so that the chain of rules is complete.
        self._rules_for_directory(os.path.dirname(abs_path))
        ignored = self._rules.is_ignored(rel_path)
        self._ignored_cache[rel_path] = ignored
        return ignored

    # ---------------------------------------------------------------------
    # QSortFilterProxyModel
    # ---------------------------------------------------------------------

    def filterAcceptsRow(self, source_row, source_parent):
        """Hides only folders listed in settings.ignored_folders. Git-ignored
        entries are shown (dimmed), never hidden.
        """
        index = self.sourceModel().index(source_row, 0, source_parent)
        if not index.isValid():
            return True
        return self.sourceModel().fileName(index) not in settings.ignored_folders

    def data(self, index, role=Qt.DisplayRole):
        """Returns a dimmed, italic style for ignored entries. Selected rows
        keep their normal selection colours, because Qt ignores ForegroundRole
        for the selected item.
        """
        if not index.isValid() or role not in (Qt.ForegroundRole, Qt.FontRole):
            return super().data(index, role)
        if not self.is_ignored(self.filePath(index)):
            return super().data(index, role)
        if role == Qt.ForegroundRole:
            return self._ignored_brush()
        font = super().data(index, Qt.FontRole)
        font = QFont(font) if font is not None else QFont()
        font.setItalic(True)
        return font

    def filePath(self, proxy_index):
        """Returns the absolute path of a proxy index."""
        return self.sourceModel().filePath(self.mapToSource(proxy_index))

    def _ignored_brush(self):
        theme = themes.THEMES.get(settings.color_scheme, {})
        return QBrush(QColor(theme.get('ignored_color', DEFAULT_IGNORED_COLOR)))

    # ----------------------
    # Overridden methods to ensure directories can still expand
    # ----------------------

    def hasChildren(self, parent):
        """Delegate hasChildren to the source model so the tree can show expandable folders."""
        source_index = self.mapToSource(parent)
        return self.sourceModel().hasChildren(source_index)

    def canFetchMore(self, parent):
        """Ask the source model if it can fetch more items for lazy loading."""
        source_index = self.mapToSource(parent)
        return self.sourceModel().canFetchMore(source_index)

    def fetchMore(self, parent):
        """Delegate fetchMore to the source model so subfolders are properly loaded."""
        source_index = self.mapToSource(parent)
        self.sourceModel().fetchMore(source_index)


class ProjectExplorer(QDockWidget):

    closed = Signal(object)

    def __init__(self, editor_panel, root_path=None, parent=None):
        super().__init__(os.path.basename(root_path), parent)
        self._editor_panel = editor_panel

        # Our local "clipboard" for cut/copy/paste
        self._clipboard_operation = None  # 'cut' or 'copy'
        self._clipboard_source_path = None

        self._display_root = root_path or QDir.currentPath()
        settings.current_folder = self._display_root

        # Underlying LazyQFileSystemModel. Hidden (dot) files are shown, as in
        # VSCode.
        self._model = LazyQFileSystemModel(self)
        self._model.setFilter(
            QDir.AllDirs | QDir.Files | QDir.NoDotAndDotDot | QDir.Hidden)

        # The proxy hides excluded folders and dims git-ignored entries
        self._filter_proxy = ProjectTreeProxyModel(self)
        self._filter_proxy.setSourceModel(self._model)
        self._filter_proxy.set_root_folder(self._display_root)

        # Create a container widget and layout
        container_widget = QWidget(self)
        layout = QVBoxLayout(container_widget)
        layout.setContentsMargins(*themes.OUTER_CONTENT_MARGINS)

        # Create our TreeView and attach the proxy model
        self._tree_view = QTreeView(container_widget)
        self._tree_view.setModel(self._filter_proxy)
        layout.addWidget(self._tree_view)

        # Connect expanded/collapsed signals through the proxy => model
        self._tree_view.expanded.connect(self._on_expanded_proxy)
        self._tree_view.collapsed.connect(self._on_collapsed_proxy)
        # Repaint when the ignore rules change (e.g. a .gitignore was edited)
        self._filter_proxy.ignore_rules_changed.connect(
            self._tree_view.viewport().update)

        # Hide columns other than the file name
        self._set_single_column_view(True)

        # Configure QTreeView
        self._tree_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self._tree_view.customContextMenuRequested.connect(self._show_context_menu)
        self._tree_view.doubleClicked.connect(self._on_double_click)

        # Set our container widget as the dock widget's main widget
        self.setWidget(container_widget)

        # Show and expand the root folder
        self._show_root()

        # Set up global keyboard shortcuts
        self._setup_shortcuts()

    def _show_root(self):
        """Makes the root folder visible and expanded."""
        self._model.setRootPath(self._display_root)
        root_idx = self._model.index(self._display_root)
        if root_idx.isValid():
            proxy_root_index = self._filter_proxy.mapFromSource(root_idx)
            self._tree_view.setRootIndex(proxy_root_index)
            self._tree_view.expand(proxy_root_index)

    def _setup_shortcuts(self):
        """Set up keyboard shortcuts for common actions."""
        shortcut_f2 = QShortcut(QKeySequence("F2"), self)
        shortcut_f2.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut_f2.activated.connect(lambda: self._handle_rename_shortcut())
        
        shortcut_delete = QShortcut(QKeySequence.Delete, self)
        shortcut_delete.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut_delete.activated.connect(lambda: self._handle_delete_shortcut())
        
        shortcut_cut = QShortcut(QKeySequence.Cut, self)
        shortcut_cut.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut_cut.activated.connect(lambda: self._handle_cut_shortcut())
        
        shortcut_copy = QShortcut(QKeySequence.Copy, self)
        shortcut_copy.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut_copy.activated.connect(lambda: self._handle_copy_shortcut())
        
        shortcut_paste = QShortcut(QKeySequence.Paste, self)
        shortcut_paste.setContext(Qt.WidgetWithChildrenShortcut)
        shortcut_paste.activated.connect(lambda: self._handle_paste_shortcut())

    def _handle_rename_shortcut(self):
        """Handle F2 shortcut for rename."""
        proxy_index = self._tree_view.selectionModel().currentIndex()
        if proxy_index.isValid():
            source_index = self._filter_proxy.mapToSource(proxy_index)
            if source_index.isValid():
                path = self._model.filePath(source_index)
                self._rename_file_or_folder(path)

    def _handle_delete_shortcut(self):
        """Handle Delete shortcut for delete."""
        proxy_index = self._tree_view.selectionModel().currentIndex()
        if proxy_index.isValid():
            source_index = self._filter_proxy.mapToSource(proxy_index)
            if source_index.isValid():
                path = self._model.filePath(source_index)
                self._delete_file_or_folder(path)

    def _handle_cut_shortcut(self):
        """Handle Ctrl+X shortcut for cut."""
        proxy_index = self._tree_view.selectionModel().currentIndex()
        if proxy_index.isValid():
            source_index = self._filter_proxy.mapToSource(proxy_index)
            if source_index.isValid():
                path = self._model.filePath(source_index)
                self._clipboard_operation = 'cut'
                self._clipboard_source_path = path

    def _handle_copy_shortcut(self):
        """Handle Ctrl+C shortcut for copy."""
        proxy_index = self._tree_view.selectionModel().currentIndex()
        if proxy_index.isValid():
            source_index = self._filter_proxy.mapToSource(proxy_index)
            if source_index.isValid():
                path = self._model.filePath(source_index)
                self._clipboard_operation = 'copy'
                self._clipboard_source_path = path

    def _handle_paste_shortcut(self):
        """Handle Ctrl+V shortcut for paste."""
        if not self._clipboard_source_path:
            return

        if not self._tree_view.selectionModel().hasSelection():
            # Paste into root if nothing is selected
            root_path = self._model.rootPath()
            if os.path.isdir(root_path):
                self._paste_file_or_folder(root_path)
        else:
            proxy_index = self._tree_view.selectionModel().currentIndex()
            source_index = self._filter_proxy.mapToSource(proxy_index)
            if source_index.isValid():
                path = self._model.filePath(source_index)
                if os.path.isdir(path):
                    self._paste_file_or_folder(path)
                else:
                    # If a file is selected, use its directory
                    self._paste_file_or_folder(os.path.dirname(path))

    def is_ignored(self, abs_path) -> bool:
        """Returns True if abs_path is ignored by git rules. This is the single
        source of truth for 'ignored', used by both the tree colours and
        list_files().
        """
        return self._filter_proxy.is_ignored(abs_path)

    def list_files(self) -> list[str]:
        """Returns a list of all non-ignored files under the display root.
        Ignored files, and everything inside ignored folders, are skipped, so
        that Quick Open and Find in Files agree with the dimmed entries in the
        tree. If there are more than max_files files, an empty list is
        returned.
        """
        if not self._display_root:
            return []

        results = []
        for dirpath, dirnames, filenames in os.walk(self._display_root):
            # Don't descend into excluded or ignored folders
            dirnames[:] = [
                d for d in dirnames
                if d not in settings.ignored_folders
                and not self.is_ignored(os.path.join(dirpath, d))
            ]
            for f in filenames:
                abs_file = os.path.normpath(os.path.join(dirpath, f))
                if not self.is_ignored(abs_file):
                    results.append(abs_file)
                    if len(results) > settings.max_files:
                        logger.warning("Too many files in project")
                        return []

        return results

    @classmethod
    def open_folder(cls, editor_panel, parent=None) -> object | None:
        """Shows a folder picker dialog to open a folder.
        If a folder is selected, a ProjectExplorer instance is created and returned.
        Otherwise None is returned.
        """
        options = QFileDialog.Options(QFileDialog.ShowDirsOnly)
        if os.environ.get("DONT_USE_NATIVE_FILE_DIALOG", False):
            options |= QFileDialog.Option.DontUseNativeDialog
            logger.info('not using native file dialog')
        selected_dir = QFileDialog.getExistingDirectory(parent,
            "Open Project Folder", "", options=options)
        if not selected_dir:
            return None
        settings.current_folder = selected_dir
        # Add selected folder to project folders but make sure we don't
        # duplicate
        settings.project_folders = '::'.join(
            set(str(settings.project_folders).split('::')) | {selected_dir})
        explorer = cls(editor_panel, root_path=selected_dir, parent=parent)
        return explorer

    def _on_expanded_proxy(self, proxy_index):
        """Convert the proxy index to the source model index and notify LazyQFileSystemModel.
        """
        source_index = self._filter_proxy.mapToSource(proxy_index)
        if source_index.isValid():
            path = self._model.filePath(source_index)
            self._model.notify_path_expanded(path)

    def _on_collapsed_proxy(self, proxy_index):
        """Convert the proxy index to the source model index and notify LazyQFileSystemModel.
        """
        source_index = self._filter_proxy.mapToSource(proxy_index)
        if source_index.isValid():
            path = self._model.filePath(source_index)
            self._model.notify_path_collapsed(path)

    def _set_single_column_view(self, single_column=True):
        """If single_column=True, show only the file name column with no header."""
        if single_column:
            # Hide columns 1,2,3 (Size, Type, Date Modified) and hide the header
            self._tree_view.setHeaderHidden(True)
            for col in range(1, 4):
                self._tree_view.setColumnHidden(col, True)
        else:
            # Show all columns and show the header
            self._tree_view.setHeaderHidden(False)
            for col in range(1, 4):
                self._tree_view.setColumnHidden(col, False)

    def _on_double_click(self, proxy_index: QModelIndex):
        """Open file on double-click if it's not a directory."""
        source_index = self._filter_proxy.mapToSource(proxy_index)
        path = self._model.filePath(source_index)
        if os.path.isfile(path):
            logger.info(f"Double-click opening file: {path}")
            self._editor_panel.open_file(path)
        else:
            logger.info(f"Double-clicked on directory: {path}")

    def _show_context_menu(self, pos):
        """Build and show a context menu on right-click."""
        proxy_index = self._tree_view.indexAt(pos)
        source_index = self._filter_proxy.mapToSource(proxy_index)

        menu = QMenu(self)

        if not source_index.isValid():
            # Clicked on empty space
            new_file_action = menu.addAction("New File…")
            new_folder_action = menu.addAction("New Folder…")
            chosen_action = menu.exec_(self._tree_view.mapToGlobal(pos))

            if chosen_action == new_file_action:
                root_path = self._model.rootPath()
                if os.path.isdir(root_path):
                    self._create_new_file(root_path)
            elif chosen_action == new_folder_action:
                root_path = self._model.rootPath()
                if os.path.isdir(root_path):
                    self._create_new_folder(root_path)

        else:
            path = self._model.filePath(source_index)
            is_file = os.path.isfile(path)

            if is_file:
                # Right-clicked on a file
                open_action = menu.addAction("Open")
                open_sys_action = menu.addAction("Open containing folder")
                rename_action = menu.addAction("Rename…")
                rename_action.setShortcut(QKeySequence("F2"))
                delete_action = menu.addAction("Delete")
                delete_action.setShortcut(QKeySequence.Delete)

                menu.addSeparator()
                cut_action = menu.addAction("Cut")
                cut_action.setShortcut(QKeySequence.Cut)
                copy_action = menu.addAction("Copy")
                copy_action.setShortcut(QKeySequence.Copy)
                paste_action = menu.addAction("Paste")
                paste_action.setShortcut(QKeySequence.Paste)
                paste_action.setEnabled(self._clipboard_source_path is not None)

                chosen_action = menu.exec_(self._tree_view.mapToGlobal(pos))
                if chosen_action == open_action:
                    self._editor_panel.open_file(path)
                elif chosen_action == open_sys_action:
                    # Open the file's parent folder
                    containing_folder = os.path.dirname(path)
                    try:
                        QDesktopServices.openUrl(QUrl.fromLocalFile(containing_folder))
                    except Exception as e:
                        QMessageBox.warning(self, "Error", f"Failed to open folder:\n{str(e)}")
                elif chosen_action == rename_action:
                    self._rename_file_or_folder(path)
                elif chosen_action == delete_action:
                    self._delete_file_or_folder(path)
                elif chosen_action == cut_action:
                    self._clipboard_operation = 'cut'
                    self._clipboard_source_path = path
                elif chosen_action == copy_action:
                    self._clipboard_operation = 'copy'
                    self._clipboard_source_path = path
                elif chosen_action == paste_action:
                    self._paste_file_or_folder(path)

            else:
                # Right-clicked on a folder
                open_action = menu.addAction("Open")
                open_action.setShortcut(QKeySequence.Open)
                open_sys_action = menu.addAction("Open folder")
                new_file_action = menu.addAction("New File…")
                new_file_action.setShortcut(QKeySequence.New)
                new_folder_action = menu.addAction("New Folder…")
                new_folder_action.setShortcut(QKeySequence("Ctrl+Shift+N"))
                rename_action = menu.addAction("Rename…")
                rename_action.setShortcut(QKeySequence("F2"))
                delete_action = menu.addAction("Delete")
                delete_action.setShortcut(QKeySequence.Delete)

                menu.addSeparator()
                cut_action = menu.addAction("Cut")
                cut_action.setShortcut(QKeySequence.Cut)
                copy_action = menu.addAction("Copy")
                copy_action.setShortcut(QKeySequence.Copy)
                paste_action = menu.addAction("Paste")
                paste_action.setShortcut(QKeySequence.Paste)
                paste_action.setEnabled(self._clipboard_source_path is not None)

                chosen_action = menu.exec_(self._tree_view.mapToGlobal(pos))
                if chosen_action == open_action:
                    # Expand in the tree if not already expanded
                    if proxy_index.isValid() and not self._tree_view.isExpanded(proxy_index):
                        self._tree_view.expand(proxy_index)
                elif chosen_action == open_sys_action:
                    # Open the folder in system browser
                    try:
                        QDesktopServices.openUrl(QUrl.fromLocalFile(path))
                    except Exception as e:
                        QMessageBox.warning(self, "Error", f"Failed to open folder:\n{str(e)}")
                elif chosen_action == new_file_action:
                    self._create_new_file(path)
                elif chosen_action == new_folder_action:
                    self._create_new_folder(path)
                elif chosen_action == rename_action:
                    self._rename_file_or_folder(path)
                elif chosen_action == delete_action:
                    self._delete_file_or_folder(path)
                elif chosen_action == cut_action:
                    self._clipboard_operation = 'cut'
                    self._clipboard_source_path = path
                elif chosen_action == copy_action:
                    self._clipboard_operation = 'copy'
                    self._clipboard_source_path = path
                elif chosen_action == paste_action:
                    self._paste_file_or_folder(path)

    def _create_new_file(self, folder):
        """Create a new file in the specified folder."""
        if not os.path.isdir(folder):
            return

        file_name, ok = QInputDialog.getText(self, "New File", "File name:")
        if not ok or not file_name:
            return

        # Add default extension if none provided
        if '.' not in file_name:
            file_name += '.txt'

        file_path = os.path.join(folder, file_name)

        try:
            with open(file_path, 'w', encoding='utf8') as f:
                f.write("")
            logger.info(f"Created file: {file_path}")
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to create file:\n{str(e)}")

    def _create_new_folder(self, parent_folder):
        """Creates a new subfolder inside 'parent_folder'."""
        if not os.path.isdir(parent_folder):
            return
        folder_name, ok = QInputDialog.getText(self, "New Folder", "Folder name:")
        if not ok or not folder_name:
            return

        new_path = os.path.join(parent_folder, folder_name)
        try:
            os.mkdir(new_path)
            logger.info(f"Created folder: {new_path}")
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to create folder:\n{str(e)}")

    def _rename_file_or_folder(self, path):
        """Rename a file or folder via an input dialog, then rename in filesystem."""
        old_name = os.path.basename(path)
        parent_dir = os.path.dirname(path)
        
        # Show dialog with current name pre-filled
        new_name, ok = QInputDialog.getText(
            self, 
            "Rename", 
            f"Rename '{old_name}' to:",
            text=old_name
        )
        
        if not ok or not new_name or new_name == old_name:
            return
            
        new_path = os.path.join(parent_dir, new_name)
        
        # Check if target already exists
        if os.path.exists(new_path):
            QMessageBox.warning(self, "Error", f"'{new_name}' already exists.")
            return
            
        try:
            os.rename(path, new_path)
            logger.info(f"Renamed '{old_name}' to '{new_name}'")
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to rename:\n{str(e)}")

    def _delete_file_or_folder(self, path):
        """Delete a file or entire folder."""
        reply = QMessageBox.question(
            self, "Delete",
            f"Delete '{path}'?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No
        )
        if reply == QMessageBox.No:
            return
        try:
            if os.path.isfile(path):
                os.remove(path)
            else:
                shutil.rmtree(path)
            logger.info(f"Deleted: {path}")
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to delete:\n{str(e)}")

    def _paste_file_or_folder(self, target_path):
        """Paste files/folders from our local 'clipboard_operation' into target_path."""
        if not self._clipboard_operation or not self._clipboard_source_path:
            return
        if os.path.isfile(target_path):
            target_path = os.path.dirname(target_path)
        if not os.path.isdir(target_path):
            QMessageBox.warning(self, "Error", "Target is not a valid folder.")
            return

        src = self._clipboard_source_path
        dst = os.path.join(target_path, os.path.basename(src))

        # Handle the case where source and destination are the same (copy operation only)
        if self._clipboard_operation == 'copy' and os.path.abspath(src) == os.path.abspath(dst):
            base_name = os.path.basename(src)
            if os.path.isfile(src) and '.' in base_name:
                # For files with extensions
                name, ext = os.path.splitext(base_name)
                dst = os.path.join(target_path, f"{name} (Copy){ext}")
            else:
                # For folders or files without extensions
                dst = os.path.join(target_path, f"{base_name} (Copy)")

            # If that name also exists, add numbers
            counter = 2
            while os.path.exists(dst):
                if os.path.isfile(src) and '.' in base_name:
                    name, ext = os.path.splitext(base_name)
                    dst = os.path.join(target_path, f"{name} (Copy {counter}){ext}")
                else:
                    dst = os.path.join(target_path, f"{base_name} (Copy {counter})")
                counter += 1

        try:
            if self._clipboard_operation == 'copy':
                if os.path.isdir(src):
                    shutil.copytree(src, dst)
                else:
                    shutil.copy2(src, dst)
            elif self._clipboard_operation == 'cut':
                shutil.move(src, dst)
            logger.info(f"{self._clipboard_operation.title()} '{src}' to '{dst}'")
        except Exception as e:
            QMessageBox.warning(self, "Error", f"Failed to {self._clipboard_operation}:\n{str(e)}")

        self._clipboard_operation = None
        self._clipboard_source_path = None

    def closeEvent(self, event):
        # Add selected folder to project folders but make sure we don't
        # duplicate
        settings.project_folders = '::'.join(
            set(str(settings.project_folders).split('::')) - {self._display_root})
        super().closeEvent(event)
        self.closed.emit(self)
