from qtpy.QtWidgets import QWidget, QVBoxLayout, QApplication
from qtpy.QtCore import Signal, QTimer, QEventLoop, QThread
from qtconsole.rich_jupyter_widget import RichJupyterWidget
from qtconsole.manager import QtKernelManager
import os
import ast
import logging
import sys
import time
import uuid
import json
from concurrent.futures import Future
from ... import settings
from ...themes import THEMES, OUTER_CONTENT_MARGINS
from ... import watchdog
from . import kernel_installer
logger = logging.getLogger(__name__)

# MIME type of the workspace preview table that an OpenSesame experiment
# publishes on iopub while it runs (libopensesame.heartbeat). The tab turns
# such messages into workspace_updated signals instead of showing them.
WORKSPACE_MIME_TYPE = 'application/x-opensesame-workspace'

# How long (s) the tab waits for the kernel's answer to a workspace query
# before it gives up on it. A query normally takes well under a second.
WORKSPACE_QUERY_TIMEOUT = 10.0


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
    # Emitted when the kernel replies to a cell (msg_id, execute_reply
    # content). Reliable for any cell started through this tab, including
    # execute_tracked(); see is_busy() for whether a cell is still running.
    cell_finished = Signal(str, object)
    # Emitted (on the GUI thread) when this tab restarted its own kernel
    # through restart_kernel(), i.e. a restart that qtconsole does not
    # announce with kernel_restarted.
    kernel_relinked = Signal()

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
        # Message IDs of workspace queries that the kernel did not answer in
        # time (see _on_workspace_query_timeout). A reply that comes after
        # all is recognized by this and dropped: it must not show up in the
        # console as output, nor count as the end of a cell.
        self._timed_out_messages = set()
        # Futures of requests that wait for their execute_reply (see
        # _shell_reply), by msg_id
        self._pending_replies = {}
        # Flag to prevent recursive workspace updates
        self._updating_workspace = False
        # Dictionary to accumulate outputs per message ID
        self._accumulated_outputs = {}
        # The execution state of the kernel as last reported on iopub:
        # 'busy' or 'idle'. See is_busy().
        self.execution_state = 'idle'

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
        # Emitted by qtconsole when the kernel died and was restarted in
        # this tab (also for a manual restart). The tab then drops the
        # bookkeeping of the old kernel and queries the new one.
        self.kernel_manager.kernel_restarted.connect(self._on_kernel_restarted)
        self.kernel_relinked.connect(self._on_kernel_relinked)
        # Emitted by qtconsole when the execute_reply of a cell that this
        # widget registered arrives (also for cells started with
        # execute_tracked). Carries the execute_reply message.
        self.jupyter_widget.executed.connect(self._on_widget_executed)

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

    def _on_kernel_restarted(self):
        """The kernel died and a fresh one was started in this tab. The old
        kernel never answers the requests that were sent to it, so their
        bookkeeping is dropped here; otherwise a workspace query that was in
        flight when the kernel died would keep ``_updating_workspace`` set
        forever, and the workspace explorer would never be updated again.
        The new kernel starts out empty and idle, and is asked for its
        workspace right away, so that the workspace explorer is linked to
        the new kernel immediately.
        """
        for msg_id in set(self._pending_messages) | set(self._accumulated_outputs):
            self._cleanup_message_ids(msg_id)
        self._pending_replies.clear()
        self._timed_out_messages.clear()
        self.execution_state = 'idle'
        self._updating_workspace = False
        logger.info('Kernel %s was restarted; relinking the workspace',
                    self.kernel_name)
        self.update_workspace()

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
        # Requests that are answered on the shell channel (user_expressions)
        self.jupyter_widget.kernel_client.shell_channel.message_received.connect(
            self._handle_shell_reply)

    def _handle_iopub_message(self, msg):
        """Handle messages from the kernel's IOPub channel"""
        msg_type = msg.get('msg_type', '')
        content = msg.get('content', {})
        parent_header = msg.get('parent_header', {})
        msg_id = parent_header.get('msg_id')

        # Track the kernel's execution state, for is_busy(). Also for a
        # request that was given up on: its final 'idle' is what makes the
        # kernel idle again.
        if msg_type == 'status':
            if content.get('execution_state') in ('busy', 'idle'):
                self.execution_state = content['execution_state']
        elif msg_type == 'execute_input':
            self.execution_state = 'busy'

        # A late reply to a workspace query that was given up on (see
        # _on_workspace_query_timeout): drop it, until the kernel reports
        # that this request is done. It must not show up in the console as
        # output, nor count as the end of a cell.
        if msg_id in self._timed_out_messages:
            if msg_type == 'status' and content.get('execution_state') == 'idle':
                self._timed_out_messages.discard(msg_id)
                self._accumulated_outputs.pop(msg_id, None)
            return

        # A workspace preview table published by an OpenSesame experiment (see
        # libopensesame.heartbeat) is passed on as a workspace_updated signal
        # and not shown: the widget has no renderer for it, and it must not
        # end up in the output of the running cell either.
        if msg_type == 'display_data' and \
                WORKSPACE_MIME_TYPE in content.get('data', {}):
            self._handle_workspace_message(
                content['data'][WORKSPACE_MIME_TYPE])
            return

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

    def _handle_workspace_message(self, payload):
        """Turn a workspace preview table published by the kernel into a
        workspace_updated signal. ``payload`` is the JSON string of
        libopensesame.Experiment.publish_workspace(); its ``table`` has the
        same shape as the result of get_workspace_async():
        ``{name: {'type': ..., 'preview': ...}}``.
        """
        try:
            table = json.loads(payload).get('table', {})
        except (TypeError, ValueError, AttributeError):
            logger.warning('Ignoring malformed workspace message',
                           exc_info=True)
            return
        if isinstance(table, dict):
            self.workspace_updated.emit(table)

    def _on_widget_executed(self, msg):
        """The kernel has replied to a cell that was started through this
        widget (or with execute_tracked). Emitted for every cell; a caller
        that waits for one particular cell matches `cell_finished` against
        the msg_id that execute_tracked() returned.
        """
        msg_id = msg.get('parent_header', {}).get('msg_id')
        self.cell_finished.emit(msg_id, msg.get('content', {}))

    def _cleanup_message_ids(self, msg_id):
        """Clean up message IDs from tracking sets"""
        self._pending_messages.pop(msg_id, None)
        self._pending_replies.pop(msg_id, None)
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
        """Trigger a workspace update and emit the signal when complete.
        The update is skipped while one is already in progress, and while
        there is no kernel to ask (it is being killed or restarted: the tab
        relinks by itself once the new kernel is up, see
        _on_kernel_restarted).
        """
        if self._updating_workspace:
            logger.debug("Workspace update already in progress, skipping")
            return
        if not self.kernel_manager.has_kernel or self.kernel_manager.shutting_down:
            return
        self._updating_workspace = True
        future = self.get_workspace_async()
        # The kernel may die or be restarted before it answers (a cell that
        # crashes the kernel does). The reply then never comes, and the
        # workspace explorer would never be updated again. The restart
        # itself drops the query (see _on_kernel_restarted); the timeout
        # covers a kernel that is alive but does not answer.
        QTimer.singleShot(int(WORKSPACE_QUERY_TIMEOUT * 1000),
                          lambda: self._on_workspace_query_timeout(future))
        future.add_done_callback(self._on_workspace_update_complete)

    def _on_workspace_query_timeout(self, future):
        """The kernel did not answer a workspace query in time: give up on
        it, so that the next update is not blocked forever. Only when the
        kernel is still there, but silent: during a restart the query is
        dropped by _on_kernel_restarted, and the relink starts a new one.
        """
        if future.done() or not self._updating_workspace:
            return
        if not self.kernel_manager.has_kernel:
            return
        logger.warning('Kernel %s did not answer the workspace query within '
                       '%s s', self.kernel_name, WORKSPACE_QUERY_TIMEOUT)
        for msg_id, pending in list(self._pending_messages.items()):
            if pending is future:
                # Its reply may still come: when it does, it is dropped (see
                # _handle_iopub_message).
                self._timed_out_messages.add(msg_id)
                self._cleanup_message_ids(msg_id)
        # Give up on the query. The explorer keeps what it has: an empty
        # table would suggest an empty workspace, which is not what happened.
        self._updating_workspace = False

    def _on_workspace_update_complete(self, future):
        """Handle completion of workspace update. The explorer keeps its
        current contents when the kernel did not answer: an empty table
        would suggest an empty workspace, which is not what happened.
        """
        try:
            workspace_data = future.result()
            logger.info("Workspace updated")
            kernel_pid = workspace_data.pop('__kernel_pid', None)
            if kernel_pid is not None:
                watchdog.register_subprocess(kernel_pid)
            self.workspace_updated.emit(workspace_data)
        except Exception as e:
            logger.error(f"Error updating workspace: {e}")
            self.workspace_updated.emit({})
        finally:
            self._updating_workspace = False


    def execute_code(self, code):
        """Execute a code snippet in this kernel. Returns the msg_id of the
        execution, or None if the code could not be sent.
        """
        return self.jupyter_widget.execute(code)

    def execute_tracked(self, code):
        """Execute a code snippet in this kernel, like execute_code(), and
        also track it: the cell is echoed in the console, its output is
        shown, and the tab knows its msg_id, so that a caller can wait for
        this particular cell to finish (execution_complete carries the
        msg_id) and can interrupt or time out on it. Returns the msg_id, or
        None if the code could not be sent.
        """
        msg_id = self.kernel_client.execute(code, store_history=True)
        if not msg_id:
            return None
        # Register the request with the widget, as its own _execute() does,
        # so that its output is shown and `executed` is emitted on completion.
        self.jupyter_widget._request_info['execute'][msg_id] = \
            self.jupyter_widget._ExecutionRequest(msg_id, 'user', False)
        self.jupyter_widget.executing.emit(code)
        return msg_id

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

    def query_json(self, expr, timeout=5.0):
        """Evaluate `expr` in the kernel silently and return the JSON-decoded
        result, or None.

        The result travels as a `user_expression` in the execute_reply on the
        shell channel, so it does not depend on the kernel's stdout, on the
        iopub channel being drained, or on the tab's output bookkeeping. The
        kernel serializes the value itself (as JSON), so None, strings,
        lists and dicts all survive the trip. Returns None if the kernel did
        not answer in time, or if the expression could not be evaluated.
        """
        # The executed code only makes json available; the expression itself
        # is evaluated once, as a user_expression in the reply.
        reply = self._shell_reply(
            'import json', user_expressions={'result': f'json.dumps({expr})'},
            timeout=timeout)
        if reply is None:
            return None
        expression = (reply.get('user_expressions') or {}).get('result')
        if not isinstance(expression, dict) or expression.get('status') != 'ok':
            logger.warning('Kernel could not evaluate %r: %s', expr, expression)
            return None
        try:
            # The text/plain form of a string is its repr, so the JSON text
            # arrives quoted: '"hello"'. literal_eval (not eval) unwraps
            # it; anything else is already the JSON text itself.
            text = expression['data']['text/plain']
            try:
                return json.loads(text)
            except ValueError:
                return json.loads(ast.literal_eval(text))
        except (KeyError, TypeError, ValueError, SyntaxError):
            logger.warning('Kernel returned an unreadable value for %r: %s',
                           expr, expression)
            return None

    def _shell_reply(self, code, user_expressions=None, timeout=5.0):
        """Executes `code` silently and waits for its execute_reply on the
        shell channel. Returns the reply's content dict, or None.

        The reply is delivered through a Qt signal, so on the GUI thread the
        event loop is processed while waiting (see _wait_for_future).
        """
        msg_id = self.kernel_client.execute(
            code, silent=True, store_history=False,
            user_expressions=user_expressions)
        if not msg_id:
            return None
        future = Future()
        self._pending_replies[msg_id] = future
        result = self._wait_for_future(future, timeout)
        self._pending_replies.pop(msg_id, None)
        return result

    def _handle_shell_reply(self, msg):
        """Resolves the future of a request that waits for its reply (see
        _shell_reply). Connected to the shell channel in
        _setup_output_interception.
        """
        msg_id = msg.get('parent_header', {}).get('msg_id')
        future = self._pending_replies.get(msg_id)
        if future is not None and not future.done():
            future.set_result(msg.get('content', {}))

    def execute_and_return_result(self, code, timeout=5.0):
        """Execute code silently and return the captured output synchronously.

        The result arrives through a Qt signal, so when this is called on the
        GUI thread the event loop is processed while waiting (otherwise the
        call could never return). From any other thread it simply blocks.
        """
        future = self.execute_and_get_future(code)
        return self._wait_for_future(future, timeout)

    @staticmethod
    def _wait_for_future(future, timeout):
        """Waits for a future that is resolved on the Qt event loop.

        Returns the result, or None if the kernel did not answer in time or
        answered with an error.
        """
        app = QApplication.instance()
        deadline = time.monotonic() + timeout
        while not future.done():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.error('Failed to get result: the kernel did not answer '
                             'within %s s', timeout)
                return None
            if app is not None and QThread.currentThread() == app.thread():
                # On the GUI thread: the reply is delivered through a signal
                # that needs the event loop, so give it a chance to run.
                app.processEvents(QEventLoop.AllEvents, 50)
                time.sleep(0.005)
            else:
                time.sleep(0.01)
        try:
            return future.result(timeout=0)
        except Exception as e:  # noqa: BLE001  (reported to the caller)
            logger.error('Failed to get result: %s', e)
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
                __preview = __preview[:47] + '...'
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

    def is_busy(self):
        """Whether the kernel is executing a cell, as far as the tab knows:
        True once a 'busy' status (or an execute_input) was received on iopub
        and no 'idle' status after that. The state is only updated by
        messages, so a kernel that died without a final status stays 'busy'.
        """
        return self.execution_state == 'busy'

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

    def force_restart_kernel(self, now=True):
        """Restart the kernel in place right away, without asking the user,
        and relink the workspace explorer to the new kernel once it is up.
        Unlike a kernel that the autorestarter brings back, this restart is
        not announced by qtconsole's kernel_restarted signal, so the tab
        announces it itself (kernel_relinked).

        Args:
            now: passed on to the kernel manager: True kills the kernel at
                once, False gives it a moment to shut down cleanly.

        Returns True if the kernel is being restarted, False if there is no
        kernel to restart. Blocks until the new kernel has been started,
        which takes a few seconds: call it off the GUI thread (as
        OpenSesame does when an experiment is stopped forcibly).
        """
        if not self.kernel_manager.has_kernel:
            return False
        logger.info('Restarting kernel %s in place', self.kernel_name)
        self.kernel_manager.restart_kernel(now=now)
        # A Qt signal, so that the relink runs on the GUI thread also when
        # this is called from a worker thread.
        self.kernel_relinked.emit()
        return True

    def _on_kernel_relinked(self):
        """A restart started by force_restart_kernel() has brought a new
        kernel up: relink, as after a kernel that the autorestarter brought
        back (see _on_kernel_restarted)."""
        self._on_kernel_restarted()

    def shutdown_kernel(self):
        """Shutdown the kernel, and remove the temporary kernelspec of a
        kernel that was started from a Python executable without a name.
        """
        self.kernel_client.stop_channels()
        try:
            self.kernel_manager.shutdown_kernel()
        except Exception:  # noqa: BLE001  (the kernel may have died already)
            logger.warning('Could not shut down kernel %s', self.kernel_name,
                           exc_info=True)
        kernel_installer.remove_temporary_kernelspec(self.temporary_spec_dir)
        self.temporary_spec_dir = None
