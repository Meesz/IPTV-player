import logging

from PyQt6.QtCore import QObject, pyqtSignal

from core.errors import RepositoryError
from core.models import PlaylistReference, PlaylistSourceType
from core.services.settings_service import SettingsService

logger = logging.getLogger(__name__)

SAVE_FAILED_MESSAGE = (
    "Could not save your settings. They are kept for now and will be saved with your next change; "
    "check free disk space if this continues."
)


class SettingsController(QObject):
    error_occurred = pyqtSignal(str)

    def __init__(self, settings_service: SettingsService):
        super().__init__()
        self.service = settings_service
        self._failure_reported = False

    def get_setting(self, key: str, default=None):
        val = self.service.get_setting(key)
        return val if val is not None else default

    def save_settings(self, settings: dict[str, object], *, displayed: bool = False) -> None:
        try:
            self.service.save_settings(settings, displayed=displayed)
        except RepositoryError as exc:
            logger.warning("Settings not saved yet, will retry: %s", exc)
            if not self._failure_reported:
                self._failure_reported = True
                self.error_occurred.emit(SAVE_FAILED_MESSAGE)
        else:
            self._failure_reported = False

    def save_setting(self, key: str, value):
        self.save_settings({key: value})

    def reload(self) -> None:
        self.service.reload()

    def save_active_playlist(self, reference: PlaylistReference) -> None:
        """Persist the active playlist as the restart target.

        Saving ``last_playlist_path`` recomputes identity and source type, so it is
        written first and the authoritative keys last.
        """
        is_xtream = reference.source_type == PlaylistSourceType.XTREAM
        path = "" if is_xtream else reference.path
        self.save_settings(
            {
                "last_playlist_path": path,
                "last_playlist_source_type": reference.source_type.value,
                "last_playlist_identity": reference.source_identity,
            }
        )

    @property
    def settings(self):
        return self.service.settings
