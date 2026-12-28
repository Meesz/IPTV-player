import logging

from PyQt6.QtCore import QObject, pyqtSignal

from core.models import Channel
from core.services.favorites_service import FavoritesService

logger = logging.getLogger(__name__)


class FavoritesController(QObject):
    changed = pyqtSignal()
    error_occurred = pyqtSignal(str)

    def __init__(self, service: FavoritesService):
        super().__init__()
        self.service = service

    def add_favorite(self, channel: Channel) -> bool:
        try:
            result = self.service.add_favorite(channel)
        except Exception:
            logger.exception("Failed to add favorite %.80r", channel.name)
            self.error_occurred.emit("Could not add this channel to your favorites. Try again in a moment.")
            return False
        self.changed.emit()
        return result

    def remove_favorite(self, channel: Channel) -> bool:
        try:
            result = self.service.remove_favorite(channel)
        except Exception:
            logger.exception("Failed to remove favorite %.80r", channel.name)
            self.error_occurred.emit("Could not remove this channel from your favorites. Try again in a moment.")
            return False
        self.changed.emit()
        return result

    def is_favorite(self, channel: Channel) -> bool:
        return self.service.is_favorite(channel)

    def get_favorites(self) -> list[Channel]:
        return self.service.get_favorites()

    def toggle(self, channel: Channel) -> bool:
        if self.is_favorite(channel):
            return self.remove_favorite(channel)
        return self.add_favorite(channel)
