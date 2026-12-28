import time
from enum import Enum, auto

from PyQt6.QtCore import QEvent, Qt, QTimer
from PyQt6.QtWidgets import QApplication, QLabel, QWidget

from ui.styles.themes import Themes


class NotificationType(Enum):
    INFO = auto()
    SUCCESS = auto()
    WARNING = auto()
    ERROR = auto()


_TONE_MAP = {
    NotificationType.INFO: "info",
    NotificationType.SUCCESS: "success",
    NotificationType.WARNING: "warning",
    NotificationType.ERROR: "error",
}


_DURATION_MS = 3000
_ERROR_DURATION_MS = 8000
_MARGIN = 12  # the window's content margin
_TOP = 4
_MINIMUM_WIDTH = 240
_PREFERRED_WIDTH = 620  # at the designed font size


class NotificationWidget(QLabel):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("notification_toast")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWordWrap(True)
        self.hide()
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._advance_queue)
        self._queue: list[tuple[str, NotificationType, int]] = []
        self._recent_signatures: dict[tuple[str, NotificationType], float] = {}
        self._current_signature: tuple[str, NotificationType] | None = None
        self._header: QWidget | None = None
        if parent is not None:
            parent.installEventFilter(self)

    def show_message(
        self,
        message: str,
        notification_type: NotificationType,
        duration: int | None = None,
    ) -> None:
        if duration is None:
            duration = _ERROR_DURATION_MS if notification_type == NotificationType.ERROR else _DURATION_MS
        signature = (message, notification_type)
        now = time.monotonic()
        if now - self._recent_signatures.get(signature, 0.0) < 1.5:
            return
        if self._current_signature == signature and self.isVisible():
            return
        if any(entry[:2] == signature for entry in self._queue):
            return
        if self.isVisible():
            self._queue.append((message, notification_type, duration))
            return

        self._display_message(message, notification_type, duration)

    def _display_message(
        self,
        message: str,
        notification_type: NotificationType,
        duration: int,
    ) -> None:
        self.setProperty("stateTone", _TONE_MAP[notification_type])
        style = self.style()
        assert style is not None  # a constructed widget always has a style
        style.unpolish(self)
        style.polish(self)

        self.setText(message)
        self.ensurePolished()
        self._place()
        self.show()
        self.raise_()
        self._current_signature = (message, notification_type)
        self._recent_signatures[self._current_signature] = time.monotonic()
        self.timer.start(duration)

    def _advance_queue(self) -> None:
        self.hide()
        self._current_signature = None
        if not self._queue:
            return
        message, notification_type, duration = self._queue.pop(0)
        self._display_message(message, notification_type, duration)

    def mousePressEvent(self, event) -> None:
        self.timer.stop()
        self._advance_queue()
        event.accept()

    def set_header(self, header: QWidget) -> None:
        """Keep toasts above the bottom edge of ``header``, a child of the toast's parent.

        The native video surface below it stacks above ordinary widgets and would hide them.
        """
        self._header = header
        header.installEventFilter(self)

    def _place(self) -> None:
        """Size the toast for its text and put it at the top right of the parent."""
        # A widget's parent is always a QWidget, so parentWidget() is the same object as parent().
        parent = self.parentWidget()
        if parent is None:
            return
        available = parent.width() - 2 * _MARGIN
        preferred = round(_PREFERRED_WIDTH * Themes.font_scale(QApplication.font()))
        self.setWordWrap(False)
        unwrapped = self.sizeHint().width() + 8
        self.setWordWrap(True)
        width = min(max(_MINIMUM_WIDTH, min(unwrapped, preferred)), available)
        bottom = self._header.geometry().bottom() + 1 if self._header is not None else parent.height()
        # Widen before growing past the header.
        while width < available and self.heightForWidth(width) > bottom:
            width = min(width + 40, available)
        height = self.heightForWidth(width)
        self.resize(width, height)
        self.move(parent.width() - _MARGIN - width, max(0, min(_TOP, bottom - height)))

    def eventFilter(self, watched, event):
        if (
            (watched is self.parent() or watched is self._header)
            and event.type()
            in {
                QEvent.Type.Resize,
                QEvent.Type.Move,
                QEvent.Type.Show,
            }
            and self.isVisible()
        ):
            self._place()
        return super().eventFilter(watched, event)
