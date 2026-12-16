from qtpy.QtWidgets import QWidget, QVBoxLayout
from qtpy.QtCore import Signal, QTimer
from qtconsole.rich_jupyter_widget import RichJupyterWidget
from qtconsole.manager import QtKernelManager
import os
import logging
import sys
import uuid
import json
from concurrent.futures import Future
from ... import settings
from ...themes import THEMES, OUTER_CONTENT_MARGINS
from ... import watchdog
from . import kernel_installer
logger = logging.getLogger(__name__)


class JupyterConsoleTab(QWidget):
    """Individual tab containing a Jupyter console with its own kernel

    execution_complete(output, result) is emitted once per executed cell,
    when the kernel reports that it is idle. ``output`` is the text output
    (stdout, stderr, errors and the ``text/plain`` representations of
    results and rich displays, joined with newlines). ``result`` is a dict
    with ``parts``: the raw iopub content dicts of the output messages, in
    order. Rich output is in there, untouched: a figure drawn with the
    inline matplotlib backend is a ``display_data`` part whose
    ``data['image/png']`` holds the base64 PNG (the Sigmund Analyst MCP
    server returns these to the agent; see
    ``sigmund_mcp_relay/servers/mcp_sigmund_analyst.py``).
    """""

    execution_complete = Signal(str, object)  # Signal for output interception
    workspace_updated = Signal(dict)  # Signal for workspace updates

    def __init__(self, kernel_name=None, parent=None, *,
                 kernel_spec_manager=None, python_executable=None,
                 display_name=None, temporary_spec_dir=None):
        """Args:
        kernel_name: the name of the kernelspec to start.
        kernel_spec_manager: the KernelSpecManager that resolves
            ``kernel_name``. Defaults to the manager of installed
            kernelspecs; a console started from a Python executable without
            a name uses a manager with a temporary kernelspec instead.
        python_executable: the interpreter that runs the kernel, if known.
            Defaults to the kernelspec's argv[0]. It is what the
            environment manager (code completion, code checking) uses.
        display_name: the name shown in the tab; defaults to
            ``kernel_name``.
        temporary_spec_dir: a temporary kernelspec directory that is
            removed again when the kernel is shut down.
        """
        super().__init__(parent)
        self.kernel_name = kernel_name or 'python3'
        self.display_name = display_name or self.kernel_name
        self.temporary_spec_dir = temporary_spec_dir
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(*OUTER_CONTENT_MARGINS)

        # Dictionary to track pending message results
        self._pending_messages = {}
        # Set of internal message IDs (for workspace queries, etc.)
        self._internal_messages = set()
        # Set of message IDs where output should be hidden
        self._silent_messages = set()
        # Flag to prevent recursive workspace updates
        self._updating_workspace = False
        # Dictionary to accumulate outputs per message ID
        self._accumulated_outputs = {}

        # Create Jupyter console widget
        self.jupyter_widget = RichJupyterWidget()
        self.layout.addWidget(self.jupyter_widget)

        # Set up kernel - using out-of-process kernel
        if kernel_spec_manager is not None:
            self.kernel_manager = QtKernelManager(
                kernel_name=self.kernel_name,
                kernel_spec_manager=kernel_spec_manager)
        else:
            self.kernel_manager = QtKernelManager(kernel_name=self.kernel_name)
        self.kernel_manager.start_kernel()
        # The interpreter behind this kernel: given explicitly for a kernel
        # started from a Python executable, otherwise taken from the
        # kernelspec's command line.
        if python_executable is None:
            python_executable = self._executable_from_kernel_spec()
        self.python_executable = python_executable

        self.kernel_client = self.kernel_manager.client()
        self.kernel_client.start_channels()

        # Connect the console to the kernel
        self.jupyter_widget.kernel_manager = self.kernel_manager
        self.jupyter_widget.kernel_client = self.kernel_client

        # Set up output capture
        self._setup_output_interception()
        self.jupyter_widget.set_default_style(colors='linux')
        background_color = THEMES[settings.color_scheme]['background_color']
        stylesheet = f'''QPlainTextEdit, QTextEdit {{
                background-color: '{background_color}';
                background-clip: padding;
                color: white;
                font-size: {settings.font_size}pt;
                font-family: '{settings.font_family}';
                selection-background-color: #555;
            }}
            .inverted {{
                background-color: white;
                color: black;
            }}
            .error {{ color: red; }}
            .in-prompt-number {{ font-weight: bold; }}
            .out-prompt-number {{ font-weight: bold; }}
            .in-prompt,
            .in-prompt-number {{ color: lime; }}
            .out-prompt,
            .out-prompt-number {{ color: red; }}
        '''
        self.jupyter_widget.setStyleSheet(stylesheet)
        # Recent versions of Jupyter require setting the stylesheet also on the 
        # control and page control widget. But these may not exist in older 
        # versions.
        if hasattr(self.jupyter_widget, '_control'):
            self.jupyter_widget._control.setStyleSheet(stylesheet)
        if hasattr(self.jupyter_widget, '_page_control'):
            self.jupyter_widget._page_control.setStyleSheet(stylesheet)

        # Connect execution_complete to auto-update workspace
        self.execution_complete.connect(self._on_execution_complete)

    def _executable_from_kernel_spec(self):
        """The interpreter that the kernelspec launches, i.e. argv[0]. A
        bare ``python`` or ``python3`` is resolved to the interpreter that
        runs Sigmund Analyst itself, as jupyter_client does when it starts
        the kernel.
        """
        try:
            argv = self.kernel_manager.kernel_spec.argv
        except Exception:  # noqa: BLE001  (no spec: nothing to resolve)
            logger.warning(
                'Could not determine the interpreter of kernel %s',
                self.kernel_name, exc_info=True)
            return None
        if not argv:
            return None
        executable = argv[0]
        if executable in kernel_installer.BARE_PYTHON_NAMES:
            return sys.executable
        return executable

    def _setup_output_interception(self):
        """Set up output interception to capture kernel output"""
        # Save reference to the original handler
        self._original_iopub_handler = self.jupyter_widget._dispatch        
        # Disconnect the original handler
        self.jupyter_widget.kernel_client.iopub_channel.message_received.disconnect(
            self._original_iopub_handler)        
        # Connect our handler first
        self.jupyter_widget.kernel_client.iopub_channel.message_received.connect(
            self._handle_iopub_message)

    def _handle_iopub_message(self, msg):
        """Handle messages from the kernel's IOPub channel"""
        msg_type = msg.get('msg_type', '')
        content = msg.get('content', {})
        parent_header = msg.get('parent_header', {})
        msg_id = parent_header.get('msg_id')

        # Check if this is a silent execution (output should be hidden)
        is_silent = msg_id in self._silent_messages

        # Check if this message is a response to a tracked request
        if msg_id in self._pending_messages:
            # Handle responses for workspace queries
            if msg_type == 'stream' and 'text' in content:
                future = self._pending_messages[msg_id]
                if not future.done():
                    try:
                        # Try to parse JSON output for workspace queries
                        output = content['text'].strip()
                        if output:
                            try:
                                data = json.loads(output)
                                future.set_result(data)
                            except json.JSONDecodeError:
                                future.set_result(output)
                    except Exception as e:
                        logger.error(f"Error processing message: {e}")
                        future.set_exception(e)

            # Check if response is complete
            elif msg_type == 'status' and content.get('execution_state') == 'idle':
                # Message processing is complete
                if msg_id in self._pending_messages:
                    future = self._pending_messages[msg_id]
                    # If the future is still not done, set an empty result
                    if not future.done():
                        future.set_result({})
                    # Clean up
                    self._cleanup_message_ids(msg_id)

        # Only process output for non-internal messages
        if msg_id not in self._internal_messages:
            # Initialize accumulator for this message ID if needed
            if msg_id and msg_id not in self._accumulated_outputs:
                self._accumulated_outputs[msg_id] = {
                    'text_parts': [],
                    'contents': []
                }
            
            # Accumulate different types of output
            if msg_type == 'execute_result':
                data = content.get('data', {})
                text_output = data.get('text/plain', '')
                if msg_id:
                    self._accumulated_outputs[msg_id]['text_parts'].append(text_output)
                    self._accumulated_outputs[msg_id]['contents'].append(content)

            # Capture stdout/stderr/display_data/errors
            elif msg_type in ('stream', 'display_data', 'error'):
                if msg_type == 'stream':
                    output = content.get('text', '')
                elif msg_type == 'display_data':
                    # A figure has no useful text/plain representation
                    # beyond '<Figure size ... with ... Axes>' (and a bare
                    # part may have none at all).
                    output = content.get('data', {}).get('text/plain') or ''
                else:  # error
                    output = '\n'.join(content.get('traceback', []))
                
                if msg_id:
                    self._accumulated_outputs[msg_id]['text_parts'].append(output)
                    self._accumulated_outputs[msg_id]['contents'].append(content)
            
            # Detect execution completion - EMIT ACCUMULATED OUTPUT HERE
            elif not is_silent and msg_type == 'status' and content.get('execution_state') == 'idle':
                if msg_id and msg_id in self._accumulated_outputs:
                    # Combine all accumulated outputs
                    accumulated = self._accumulated_outputs[msg_id]
                    combined_text = '\n'.join(accumulated['text_parts'])
                    
                    # Create a combined content dict with all parts
                    combined_content = {
                        'parts': accumulated['contents'],
                        'msg_id': msg_id
                    }
                    
                    # Emit once with all accumulated output
                    self.execution_complete.emit(combined_text, combined_content)
                    
                    # Clean up accumulated output
                    del self._accumulated_outputs[msg_id]
                else:
                    # No output was captured, emit empty
                    self.execution_complete.emit('', {})

        # IMPORTANT: Only forward non-silent messages to the widget
        if not is_silent or msg_type not in ('execute_result', 'display_data',
                                             'stream', 'error'):
            self._original_iopub_handler(msg)

    def _cleanup_message_ids(self, msg_id):
        """Clean up message IDs from tracking sets"""
        self._pending_messages.pop(msg_id, None)
        self._internal_messages.discard(msg_id)
        self._silent_messages.discard(msg_id)
        self._accumulated_outputs.pop(msg_id, None)

    def _on_execution_complete(self, output, content):
        """Automatically update workspace after regular code execution"""
        # Prevent recursive updates
        if self._updating_workspace:
            return        
        # Use a small delay to ensure the kernel has processed everything
        QTimer.singleShot(100, self.update_workspace)

    def update_workspace(self):
        """Trigger a workspace update and emit the signal when complete"""
        if self._updating_workspace:
            logger.debug("Workspace update already in progress, skipping")
            return
        self._updating_workspace = True        
        future = self.get_workspace_async()
        future.add_done_callback(self._on_workspace_update_complete)

    def _on_workspace_update_complete(self, future):
        """Handle completion of workspace update"""
        try:
            workspace_data = future.result()
            logger.info("Workspace updated")
            kernel_pid = workspace_data.pop('__kernel_pid', None)
            if kernel_pid is not None:
                watchdog.register_subprocess(kernel_pid)
            self.workspace_updated.emit(workspace_data)
        except Exception as e:
            logger.error(f"Error updating workspace: {e}")
            # Emit empty workspace on error
            self.workspace_updated.emit({})
        finally:
            self._updating_workspace = False


    def execute_code(self, code):
        """Execute a code snippet in this kernel"""
        return self.jupyter_widget.execute(code)

    def execute_silently(self, code, internal=False, hide_output=True):
        """
        Execute code silently without showing it in the console

        Args:
            code (str): The code to execute
            internal (bool): If True, marks this as an internal query that 
                            shouldn't trigger workspace updates
            hide_output (bool): If True, hide any output generated by this execution
        """
        msg_id = self.kernel_client.execute(code, silent=True, store_history=False)
        if msg_id:
            if internal:
                self._internal_messages.add(msg_id)
            if hide_output:
                self._silent_messages.add(msg_id)
        return msg_id

    def execute_and_return_result(self, code, timeout=5.0):
        """Execute code silently and return the captured output synchronously"""
        future = self.execute_and_get_future(code)
        try:
            return future.result(timeout=timeout)
        except Exception as e:
            logger.error(f"Failed to get result: {e}")
            return None

    def execute_and_get_future(self, code):
        """Execute code silently and return a future for the result"""
        future = Future()
        msg_id = self.execute_silently(code, internal=True, hide_output=True)
        if not msg_id:
            future.set_result(None)
            return future

        self._pending_messages[msg_id] = future
        return future

    def get_workspace_async(self):
        """Asynchronously get the variables in the kernel's workspace"""
        # Create a unique variable name for results
        result_var = f"_workspace_data_{uuid.uuid4().hex[:8]}"

        # Define the code to execute in the kernel
        code = f"""
import sys
import os
import json

{result_var} = {{'__kernel_pid': os.getpid()}}

# Get all variables from globals
for __var_name, __var_value in list(globals().items()):
    # Skip internal variables and modules
    if __var_name.startswith('_') or __var_name == '{result_var}' \
            or __var_name in ('quit', 'exit', 'In', 'Out', 'get_ipython'):
        continue
    # Determine type
    __var_type = type(__var_value).__name__
    if __var_type in ('module', 'function', 'type'):
        continue

    # Create a preview based on type
    try:
        if __var_type == 'DataMatrix':
            __preview = f"DataMatrix: {{__var_value.shape}}"
        elif __var_type == 'DataFrame':
            __preview = f"DataFrame: {{__var_value.shape[0]}}×{{__var_value.shape[1]}}"
        elif __var_type == 'Series':
            __preview = f"Series: {{len(__var_value)}}"
        elif __var_type == 'ndarray':
            __preview = f"Array: {{__var_value.shape}}"
        elif __var_type in ('list', 'tuple', 'dict', 'set'):
            __preview = f"{{__var_type}}[{{len(__var_value)}}]"
        elif __var_type in ('str', 'int', 'float', 'bool'):
            # For simple types, just use repr with limits
            __preview = repr(__var_value)
            if len(__preview) > 50:
                preview = preview[:47] + '...'
        else:
            # For other types, just show the type
            __preview = f"{{__var_type}} object"

        {result_var}[__var_name] = {{'type': __var_type, 'preview': __preview}}
    except Exception as e:
        {result_var}[__var_name] = {{'type': __var_type, 'preview': f"<Error: {{str(e)}}>"}};

# Print as JSON for easy parsing
print(json.dumps({result_var}))
"""
        return self.execute_and_get_future(code)

    def execute_file(self, filepath):
        """Execute a file in this kernel via the real %run magic."""
        # $ and {} are expanded (and {expr} evaluated!) by the magic machinery:
        for ch in ("$", "{", "}"):
            if ch in filepath:
                raise ValueError(f"unsupported character {ch!r} in path: {filepath!r}")
        # backslash sequences the magic's argument parser can't represent:
        if '\\"' in filepath or "\\\\" in filepath or filepath.endswith("\\"):
            raise ValueError(f"unsupported backslash sequence in path: {filepath!r}")
        # don't let %run's option parser read the filename as a flag:
        if filepath.startswith("-"):
            filepath = os.path.join(".", filepath)
        line = '"' + filepath.replace('"', '\\"') + '"'
        code = f"get_ipython().run_line_magic('run', {line!r})\n"
        self.jupyter_widget.execute(code)

    def change_directory(self, directory):
        """Change the kernel's working directory"""
        if os.path.exists(directory):
            code = f"import os\nos.chdir(r'{directory}')"
            self.execute_silently(code)
            return True
        return False    

    def interrupt_kernel(self):
        """Send interrupt (SIGINT) to the kernel"""
        if self.kernel_manager.has_kernel:
            logger.info(f"Sending interrupt to kernel {self.kernel_name}")
            self.kernel_manager.interrupt_kernel()
            return True
        return False

    def restart_kernel(self):
        """Restart the kernel"""
        if self.kernel_manager.has_kernel:
            logger.info(f"Restarting kernel {self.kernel_name}")
            self.jupyter_widget.request_restart_kernel()
            return True
        return False

    def shutdown_kernel(self):
        """Shutdown the kernel, and remove the temporary kernelspec of a
        kernel that was started from a Python executable without a name.
        """
        self.kernel_client.stop_channels()
        self.kernel_manager.shutdown_kernel()
        kernel_installer.remove_temporary_kernelspec(self.temporary_spec_dir)
        self.temporary_spec_dir = None
