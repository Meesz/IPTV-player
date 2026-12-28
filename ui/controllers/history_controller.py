import logging

from PyQt6.QtCore import QObject, pyqtSignal

from core.models import Channel
from core.services.history_service import HistoryService

logger = logging.getLogger(__name__)


class HistoryController(QObject):
    changed = pyqtSignal()
    error_occurred = pyqtSignal(str)

    def __init__(self, service: HistoryService):
        super().__init__()
        self.service = service

    def record_channel(self, channel: Channel, playlist_path: str) -> None:
        try:
            self.service.record_channel(channel, playlist_path)
        except Exception:
            logger.exception("Failed to record %.80r in watch history", channel.name)
            self.error_occurred.emit(
                "Could not save this channel to your watch history. Playback is not affected; "
                "check free disk space if this continues."
            )
        else:
            self.changed.emit()

    def clear(self) -> None:
        try:
            self.service.clear()
        except Exception:
            logger.exception("Failed to clear watch history")
            self.error_occurred.emit("Could not clear your watch history. Try again in a moment.")
        else:
            self.changed.emit()

    def get_recent_channels(self, limit: int = 12) -> list[Channel]:
        return self.service.get_recent_channels(limit=limit)
