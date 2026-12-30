from qtpy.QtWidgets import QVBoxLayout, QDialogButtonBox, QLabel, \
    QSizePolicy, QDialog
import logging
from pyqt_code_editor.code_editors import create_editor
from .execution_risk import RiskAssessment

logger = logging.getLogger(__name__)

MAX_MESSAGE_HEIGHT = 200


def _assessment_text(assessment: RiskAssessment) -> str:
    """Format findings and uncertainty for the confirmation dialog."""
    lines = []
    if assessment.high_risk:
        lines.append(
            'High-risk recursive deletion: confirmation is required even in '
            'unsafe mode.')
    if assessment.findings:
        lines.append('Detected risks:')
        for finding in assessment.findings:
            location = f' (line {finding.line})' if finding.line else ''
            severity = ' [HIGH RISK]' if finding.high_risk else ''
            lines.append(f'- {finding.message}{severity}{location}')
    if assessment.uncertain:
        lines.append(
            'Failed to perform a risk assessment')
        lines.extend(f'- {reason}' for reason in assessment.uncertainty_reasons)
    return '\n'.join(lines)


class ConfirmRunCodeDialog(QDialog):
    """Display code and any static risk findings, then ask for confirmation."""

    def __init__(self, parent, code: str, language: str,
                 assessment: RiskAssessment | None = None,
                 working_directory: str | None = None):
        super().__init__(parent)

        self.setWindowTitle(f'Confirm {language} code execution')

        layout = QVBoxLayout()
        self.setLayout(layout)

        if assessment is not None and assessment.requires_confirmation:
            self.risk_label = QLabel(_assessment_text(assessment), self)
            self.risk_label.setWordWrap(True)
            self.risk_label.setObjectName('control-warning')
            self.risk_label.setSizePolicy(
                QSizePolicy.Expanding, QSizePolicy.Fixed)
            layout.addWidget(self.risk_label)

        if working_directory:
            self.working_directory_label = QLabel(
                f'Working directory: {working_directory}', self)
            self.working_directory_label.setWordWrap(True)
            layout.addWidget(self.working_directory_label)

        # Create code editor for the code to be executed
        self.code_view = create_editor(language=language)
        self.code_view.setPlainText(code)
        self.code_view.setReadOnly(True)
        layout.addWidget(self.code_view)

        disclaimer_label = QLabel(
            'Carefully review code before execution. Code execution is unrestricted and can access, modify, and delete any and all files.', self)
        disclaimer_label.setWordWrap(True)
        disclaimer_label.setObjectName('control-warning')
        disclaimer_label.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        layout.addWidget(disclaimer_label)

        self.button_box = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

        self.resize(800, 600)
