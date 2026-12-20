from qtpy.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QTableView, 
                            QHeaderView, QLineEdit, QAbstractItemView, QMenu,
                            QAction)
from qtpy.QtCore import (Qt, QSortFilterProxyModel, QAbstractTableModel,
                         QModelIndex)
from qtpy.QtGui import QColor, QFont, QBrush
from ..widgets import Dock


class WorkspaceModel(QAbstractTableModel):
    """Model to display variables in the workspace"""
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self._data = {}  # Will store the workspace data
        self._headers = ["Name", "Type", "Value"]
        self._var_list = []  # List of variable names for easy access
        
        # Define type icons - would be properly set in a real implementation
        self._type_icons = {
            'int': None,
            'float': None,
            'str': None,
            'list': None,
            'dict': None,
            'DataFrame': None
        }
        
    def update_data(self, workspace_data):
        """Update the model with new workspace data"""
        self.beginResetModel()
        self._data = workspace_data
        self._var_list = list(workspace_data.keys())
        self.endResetModel()
        
    def rowCount(self, parent=QModelIndex()):
        return len(self._var_list)
    
    def columnCount(self, parent=QModelIndex()):
        return 3  # Name, Type, Value
    
    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid() or index.row() >= len(self._var_list):
            return None
        
        var_name = self._var_list[index.row()]
        var_data = self._data[var_name]
        
        if role == Qt.DisplayRole:
            if index.column() == 0:
                return var_name
            elif index.column() == 1:
                return var_data['type']
            elif index.column() == 2:
                return var_data['preview']
                
        elif role == Qt.FontRole:
            font = QFont()
            # Make variable names bold
            if index.column() == 0:
                font.setBold(True)
            return font
            
        elif role == Qt.BackgroundRole:
            # Color coding based on variable type
            type_name = var_data['type']
            if 'int' in type_name or 'float' in type_name:
                return QBrush(QColor(240, 248, 255))  # Light blue for numbers
            elif 'str' in type_name:
                return QBrush(QColor(255, 248, 240))  # Light orange for strings
            elif 'list' in type_name or 'tuple' in type_name:
                return QBrush(QColor(240, 255, 240))  # Light green for sequences
            
        return None
    
    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self._headers[section]
        return None


class WorkspaceExplorer(Dock):
    """Dock widget for exploring variables in the Jupyter workspace"""
    
    def __init__(self, parent=None, jupyter_console=None):
        """Args:
        jupyter_console: the console whose workspace is shown, either a
            JupyterConsole dock (its current tab is used) or a
            JupyterConsoleTab. The Inspect and Delete actions of the
            context menu need it; without it they are disabled.
        """
        super().__init__("workspace_explorer", parent)
        self.setObjectName('workspace_explorer')
        self.jupyter_console = jupyter_console
        # Main widget and layout
        self.main_widget = QWidget(self)
        self.setWidget(self.main_widget)
        self.layout = QVBoxLayout(self.main_widget)
        
        # Search bar
        self.search_layout = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("Filter …")
        self.search_layout.addWidget(self.search_input)
        self.layout.addLayout(self.search_layout)
        self.layout.setContentsMargins(0, 0, 0, 0)
        
        # Table view
        self.table_view = QTableView()
        self.table_view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table_view.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table_view.customContextMenuRequested.connect(self._show_context_menu)
        
        # Model setup
        self.model = WorkspaceModel(self)
        self.proxy_model = QSortFilterProxyModel(self)
        self.proxy_model.setSourceModel(self.model)
        self.proxy_model.setFilterCaseSensitivity(Qt.CaseInsensitive)
        self.proxy_model.setFilterKeyColumn(-1)  # Search all columns
        
        self.table_view.setModel(self.proxy_model)
        self.layout.addWidget(self.table_view)
        
        # Connect search field
        self.search_input.textChanged.connect(self.proxy_model.setFilterFixedString)
        
        # Set up the table appearance
        header = self.table_view.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.Interactive)  # Name
        header.setSectionResizeMode(1, QHeaderView.Interactive)  # Type
        header.setSectionResizeMode(2, QHeaderView.Stretch)      # Value
        
        # Initial column widths
        self.table_view.setColumnWidth(0, 150)  # Name
        self.table_view.setColumnWidth(1, 100)  # Type
        
        # Enable sorting
        self.table_view.setSortingEnabled(True)
        
    def update(self, workspace_data):
        """Update the view with new workspace data"""
        self.model.update_data(workspace_data)
        # Resize rows to content
        for row in range(self.model.rowCount()):
            self.table_view.resizeRowToContents(row)
            
    def _show_context_menu(self, position):
        """Show context menu for actions on variables"""
        menu = QMenu()
        
        # Get the variable at cursor position
        index = self.table_view.indexAt(position)
        if index.isValid():
            # Map through proxy model to get the actual variable name
            source_index = self.proxy_model.mapToSource(index)
            row = source_index.row()
            var_name = self.model._var_list[row]
            
            # Add actions specific to the variable
            inspect_action = QAction(f"Inspect '{var_name}'", self)
            inspect_action.triggered.connect(lambda: self.inspect(var_name))
            delete_action = QAction(f"Delete '{var_name}'", self)
            delete_action.triggered.connect(lambda: self.delete(var_name))
            for action in (inspect_action, delete_action):
                action.setEnabled(self.jupyter_console is not None)
                menu.addAction(action)
            menu.exec_(self.table_view.mapToGlobal(position))
            
    def _console_tab(self):
        """The JupyterConsoleTab whose workspace is shown, or None."""
        console = self.jupyter_console
        if console is None:
            return None
        # A JupyterConsole dock works on its current tab; a tab on itself.
        get_current_console = getattr(console, 'get_current_console', None)
        return console if get_current_console is None else get_current_console()
        
    def inspect(self, name):
        """Print the repr of variable `name` in the console."""
        tab = self._console_tab()
        if tab is not None:
            # Looked up through globals() rather than by splicing the name
            # into the code, so that any name is safe to use.
            tab.execute_code(f'print(repr(globals()[{name!r}]))')
        
    def delete(self, name):
        """Delete variable `name` from the kernel, then refresh the view."""
        tab = self._console_tab()
        if tab is None:
            return
        tab.execute_silently(f'del {name}', hide_output=True)
        # Requests on the shell channel are executed in order, so this
        # query runs after the deletion.
        tab.update_workspace()
