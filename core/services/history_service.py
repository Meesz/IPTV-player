from datetime import datetime

from core.models import Channel
from infra.db.history_repository import HistoryRepository


class HistoryService:
    def __init__(self, repository: HistoryRepository):
        self.repository = repository

    def record_channel(self, channel: Channel, playlist_path: str) -> None:
        played_at = int(datetime.now().timestamp())
        self.repository.record_channel(channel, playlist_path, played_at)

    def clear(self) -> None:
        self.repository.clear()

    def get_recent_channels(self, limit: int = 12) -> list[Channel]:
        return self.repository.get_recent_channels(limit=limit)
