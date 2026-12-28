from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlparse

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPainter
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QStyle,
    QStyleOption,
    QVBoxLayout,
)

from core.errors import ValidationError
from core.models import PlaylistReference, PlaylistSourceType, XtreamCredentials
from core.redaction import redact_url

UNENCRYPTED_WARNING = (
    "This server uses an unencrypted connection. Your username and password are sent in plain text. "
    "Use https:// if your provider supports it."
)

SourceCheck = Callable[[PlaylistReference], tuple[PlaylistReference | None, str]]


class XtreamSourceDialog(QDialog):
    """Structured form for creating or editing Xtream playlist sources.

    ``check`` returns the entry to store, or ``None`` and why it cannot be; the form then stays open.
    """

    def __init__(
        self,
        parent=None,
        reference: PlaylistReference | None = None,
        *,
        check: SourceCheck | None = None,
    ):
        super().__init__(parent)
        self.setObjectName("xtream_source_dialog")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._reference = reference
        self._check = check
        self._checked: PlaylistReference | None = None
        self._submitting = False
        self._init_ui()
        self._populate(reference)

    def paintEvent(self, event) -> None:
        opt = QStyleOption()
        opt.initFrom(self)
        painter = QPainter(self)
        style = self.style()
        assert style is not None  # a constructed widget always has a style
        style.drawPrimitive(QStyle.PrimitiveElement.PE_Widget, opt, painter, self)

    def _init_ui(self) -> None:
        self.setWindowTitle("Xtream Codes Source")
        self.setMinimumWidth(500)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 20)
        layout.setSpacing(4)

        title = QLabel("Xtream Codes source")
        title.setObjectName("dialog_title")
        layout.addWidget(title)

        hint = QLabel("Enter the Xtream-compatible server URL and credentials.")
        hint.setObjectName("dialog_subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        layout.addSpacing(16)

        form = QFormLayout()
        form.setHorizontalSpacing(16)
        form.setVerticalSpacing(12)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

        self.name_input = QLineEdit()
        self.server_input = QLineEdit()
        self.server_input.setPlaceholderText("https://provider.example")
        self.username_input = QLineEdit()
        self.password_input = QLineEdit()
        self.password_input.setEchoMode(QLineEdit.EchoMode.Password)
        if self._saved_password():
            self.password_input.setPlaceholderText("Leave blank to keep the saved password")
        self.output_combo = QComboBox()
        self.output_combo.addItems(["ts", "m3u8"])
        self.output_combo.setAccessibleName("Output format")

        form.addRow("Display name", self.name_input)
        form.addRow("Server URL", self.server_input)
        form.addRow("Username", self.username_input)
        form.addRow("Password", self.password_input)
        form.addRow("Output", self.output_combo)
        layout.addLayout(form)
        self._add_address_labels(layout)

        self.error_label = QLabel("")
        self.error_label.setTextFormat(Qt.TextFormat.PlainText)
        self.error_label.setObjectName("playlist_feedback")
        self.error_label.setProperty("stateTone", "error")
        self.error_label.setWordWrap(True)
        self.error_label.setVisible(False)
        layout.addSpacing(8)
        layout.addWidget(self.error_label)

        layout.addSpacing(16)
        layout.addWidget(self._build_buttons())

    def _add_address_labels(self, layout: QVBoxLayout) -> None:
        self.address_label = QLabel("")
        self.address_label.setTextFormat(Qt.TextFormat.PlainText)
        self.address_label.setObjectName("dialog_subtitle")
        self.address_label.setWordWrap(True)
        self.address_label.setVisible(False)
        layout.addWidget(self.address_label)

        self.insecure_label = QLabel(UNENCRYPTED_WARNING)
        self.insecure_label.setObjectName("playlist_feedback")
        self.insecure_label.setProperty("stateTone", "warning")
        self.insecure_label.setAccessibleName(UNENCRYPTED_WARNING)
        self.insecure_label.setWordWrap(True)
        self.insecure_label.setVisible(False)
        layout.addWidget(self.insecure_label)
        self.server_input.textChanged.connect(self._show_address)

    def _build_buttons(self) -> QDialogButtonBox:
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        save_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        assert save_button is not None and cancel_button is not None  # both standard buttons were requested
        save_button.setText("Save Source")
        save_button.setProperty("accent", True)
        cancel_button.setProperty("ghost", True)
        cancel_button.setAutoDefault(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        return buttons

    def _set_error(self, message: str) -> None:
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))
        self._fit_height()

    def _fit_height(self) -> None:
        # A window does not grow by itself for wrapped labels that appear later.
        layout = self.layout()
        if layout is not None:
            layout.activate()
            needed = layout.totalHeightForWidth(max(self.width(), self.minimumWidth()))
            if needed > self.height():
                self.resize(self.width(), needed)

    def _show_address(self, text: str) -> None:
        try:
            address = XtreamCredentials.normalize_server_url(text)
            parsed = urlparse(address)
        except (ValidationError, ValueError):
            address, parsed = "", urlparse("")
        usable = bool(parsed.netloc) and parsed.scheme in {"http", "https"}
        insecure = usable and parsed.scheme == "http"
        assumed = usable and "://" not in text
        self.address_label.setText(f"Address that will be used: {redact_url(address)}" if assumed else "")
        self.address_label.setVisible(assumed)
        self.insecure_label.setVisible(insecure)
        self.server_input.setAccessibleDescription(UNENCRYPTED_WARNING if insecure else "")
        self._fit_height()

    def _saved_password(self) -> str:
        reference = self._reference
        if reference and reference.source_type == PlaylistSourceType.XTREAM and reference.xtream:
            return reference.xtream.password
        return ""

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._fit_height()

    def _populate(self, reference: PlaylistReference | None) -> None:
        if reference is None or reference.source_type != PlaylistSourceType.XTREAM:
            self.output_combo.setCurrentText("ts")
            return

        xtream = reference.xtream or XtreamCredentials("", "", "", "ts")
        self.name_input.setText(reference.name)
        self.server_input.setText(xtream.server_url)
        self.username_input.setText(xtream.username)
        self.output_combo.setCurrentText(xtream.output or "ts")

    def accept(self) -> None:
        if self._submitting or self.result() == QDialog.DialogCode.Accepted:
            return
        self._set_error("")
        if not self.name_input.text().strip():
            self._set_error("Display name is required.")
            self.name_input.setFocus()
            return
        if not self.server_input.text().strip():
            self._set_error("Server URL is required.")
            self.server_input.setFocus()
            return
        if not self.username_input.text().strip():
            self._set_error("Username is required.")
            self.username_input.setFocus()
            return

        if not (self.password_input.text() or self._saved_password()):
            self._set_error("Password is required.")
            self.password_input.setFocus()
            return

        if self._check is not None:
            self._submitting = True
            try:
                self._checked, error = self._check(self.to_reference())
            finally:
                self._submitting = False
            if self._checked is None:
                self._set_error(error or "This source cannot be saved. Check the fields.")
                return

        super().accept()

    def checked_reference(self) -> PlaylistReference:
        """The entry to store after the form was accepted."""
        return self._checked or self.to_reference()

    def to_reference(self) -> PlaylistReference:
        password = self.password_input.text() or self._saved_password()
        xtream = XtreamCredentials(
            server_url=self.server_input.text().strip(),
            username=self.username_input.text().strip(),
            password=password,
            output=self.output_combo.currentText(),
        )
        base_reference = self._reference or PlaylistReference(name="", source_type=PlaylistSourceType.XTREAM)
        return PlaylistReference(
            name=self.name_input.text().strip(),
            path="",
            source_type=PlaylistSourceType.XTREAM,
            xtream=xtream,
            channel_count=base_reference.channel_count,
            last_loaded_at=base_reference.last_loaded_at,
            last_status=base_reference.last_status,
            last_error=base_reference.last_error,
        )
