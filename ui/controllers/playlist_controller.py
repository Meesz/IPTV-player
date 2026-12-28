import logging
from collections.abc import Mapping
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

from core.errors import RepositoryError, ValidationError
from core.models import Playlist, PlaylistReference, PlaylistSourceType
from core.redaction import redact_text
from core.services.playlist_service import PlaylistService
from ui.controllers.background_tasks import BackgroundTask, create_background_task, create_task_pool

logger = logging.getLogger(__name__)


class PlaylistController(QObject):
    playlist_loaded = pyqtSignal(Playlist)
    error_occurred = pyqtSignal(str)
    load_failed = pyqtSignal(str)  # the load itself failed; error_occurred follows with the same message
    save_failed = pyqtSignal(str)
    loading_started = pyqtSignal()
    loading_progress = pyqtSignal(str)
    loading_cancelled = pyqtSignal()
    loading_finished = pyqtSignal()

    def __init__(self, service: PlaylistService):
        super().__init__()
        self.service = service
        self._thread_pool = create_task_pool()
        self._active_task_id: int | None = None
        self._task_sequence = 0
        self._cancelled_task_ids: set[int] = set()
        self._workers: dict[int, BackgroundTask] = {}
        self._loading_source: tuple[PlaylistReference | str, bool] = ("", False)

    def load_playlist(self, source: PlaylistReference | str, is_url: bool = False):
        self.cancel_loading(emit_signal=True)
        self._task_sequence += 1
        task_id = self._task_sequence
        self._active_task_id = task_id
        self._loading_source = (source, is_url)

        self.loading_started.emit()
        self.loading_progress.emit("Loading playlist source")
        worker = create_background_task(
            task_id,
            self.service.load_playlist,
            source,
            is_url,
            cancel_callback=lambda: not self._is_active_task(task_id),
            update_current=False,
        )
        self._workers[task_id] = worker
        worker.signals.progress.connect(self._on_task_progress)
        worker.signals.succeeded.connect(self._on_task_succeeded)
        worker.signals.failed.connect(self._on_task_failed)
        worker.signals.finished.connect(self._on_task_finished)
        self._thread_pool.start(worker)
        return True

    def get_current_playlist(self) -> Playlist | None:
        return self.service.current_playlist

    def get_channels_by_category(self, category: str):
        if self.service.current_playlist:
            if category == "All":
                return self.service.current_playlist.channels
            return self.service.current_playlist.get_channels_by_category(category)
        return []

    def unload_current_playlist(self) -> None:
        self.service.set_current_playlist(None)

    def search_channels(
        self,
        query: str,
        *,
        category: str = "All",
        current_category_only: bool = True,
        sort_mode: str = "name_asc",
        favorite_keys: set[tuple[str, str]] | None = None,
    ):
        return self.service.search_channels(
            query,
            category=category,
            current_category_only=current_category_only,
            sort_mode=sort_mode,
            favorite_keys=favorite_keys,
        )

    def cancel_loading(self, *, emit_signal: bool = False) -> None:
        if self._active_task_id is None:
            return
        self._cancelled_task_ids.add(self._active_task_id)
        self._active_task_id = None
        if emit_signal:
            self.loading_cancelled.emit()

    def cancel_by_user(self) -> None:
        """Cancel the running load on the user's request and note that on its saved entry."""
        if self._active_task_id is None:
            return
        self._record_load_failure("Loading was cancelled.")
        self.cancel_loading(emit_signal=True)

    def _record_load_failure(self, message: str) -> None:
        source, is_url = self._loading_source
        try:
            saved = self.service.get_saved_playlist(source, is_url=is_url)
            if saved is None:
                return
            self.service.update_playlist_metadata(
                saved,
                channel_count=saved.channel_count,
                last_loaded_at=saved.last_loaded_at,
                last_status="error",
                last_error=redact_text(message),
            )
        except Exception as exc:
            # The failure itself is already shown; only its note in the library is lost.
            logger.warning("Could not save the status of a failed load: %s", type(exc).__name__)

    def save_playlist_reference(self, reference: PlaylistReference | str, is_url: bool | None = None) -> None:
        try:
            if isinstance(reference, str):
                if is_url is None:
                    raise ValueError("is_url must be provided when passing a path")
                reference = PlaylistReference(
                    name=Path(reference).name or "Playlist",
                    path=reference,
                    source_type=PlaylistSourceType.URL if is_url else PlaylistSourceType.FILE,
                )
            self.service.save_playlist_reference(reference)
        except Exception as exc:
            logger.exception("Failed to save playlist reference")
            self.error_occurred.emit(str(exc))

    def get_saved_playlists(self):
        return self.service.get_saved_playlists()

    def get_saved_playlist(
        self,
        source: PlaylistReference | str,
        is_url: bool | None = None,
    ) -> PlaylistReference | None:
        return self.service.get_saved_playlist(source, is_url=is_url)

    def get_saved_playlist_by_identity(self, identity: str) -> PlaylistReference | None:
        return self.service.get_saved_playlist_by_identity(identity)

    def remove_saved_playlist(self, source: PlaylistReference | str, is_url: bool | None = None) -> None:
        try:
            self.service.remove_playlist_reference(source, is_url=is_url)
        except Exception as exc:
            logger.exception("Failed to remove saved playlist")
            self.error_occurred.emit(str(exc))

    def import_playlists(
        self,
        playlists: list[PlaylistReference],
        *,
        active_playlist_path: str = "",
        previous_identities: Mapping[str, str] | None = None,
    ) -> str | None:
        """Save the library; return the active identity (it may have changed), or None on failure."""
        try:
            return self.service.import_playlists(
                playlists,
                active_playlist_path=active_playlist_path,
                previous_identities=previous_identities,
            )
        except Exception as exc:
            logger.exception("Failed to import %s playlists", len(playlists))
            self.error_occurred.emit(str(exc))
            return None

    def source_data_counts(self, reference: PlaylistReference) -> tuple[int, int] | None:
        """Return ``(favorites, history entries)`` saved for a source, or None if they cannot be read."""
        try:
            return self.service.source_data_counts(reference)
        except (ValidationError, RepositoryError) as exc:
            logger.warning("Could not count the saved data of a source: %s", type(exc).__name__)
            return None

    def validate_playlist_reference(self, reference: PlaylistReference) -> PlaylistReference | None:
        validated, error = self.validate_playlist_reference_detailed(reference)
        if not validated and error:
            self.error_occurred.emit(error)
        return validated

    def validate_playlist_reference_detailed(
        self,
        reference: PlaylistReference,
    ) -> tuple[PlaylistReference | None, str]:
        try:
            return self.service.validate_playlist_reference(reference), ""
        except (ValidationError, RepositoryError, OSError, ValueError) as exc:
            logger.warning("Playlist reference %.80r failed validation: %s", reference.name, exc)
            return None, str(exc)

    def test_playlist_reference(
        self,
        reference: PlaylistReference,
        *,
        progress_callback=None,
        cancel_callback=None,
    ) -> PlaylistReference:
        return self.service.probe_playlist_reference(
            reference,
            progress_callback=progress_callback,
            cancel_callback=cancel_callback,
        )

    def update_playlist_metadata(
        self,
        source: PlaylistReference | str,
        *,
        channel_count: int,
        last_loaded_at: str,
        last_status: str,
        last_error: str = "",
        is_url: bool | None = None,
    ) -> None:
        try:
            self.service.update_playlist_metadata(
                source,
                channel_count=channel_count,
                last_loaded_at=last_loaded_at,
                last_status=last_status,
                last_error=last_error,
                is_url=is_url,
            )
        except Exception as exc:
            logger.exception("Failed to update playlist metadata")
            self.error_occurred.emit(str(exc))

    def _on_task_progress(self, task_id: int, message: str) -> None:
        if not self._is_active_task(task_id):
            return
        self.loading_progress.emit(message)

    def _on_task_succeeded(self, task_id: int, playlist: object) -> None:
        if not self._is_active_task(task_id):
            return
        if isinstance(playlist, Playlist):
            self.service.set_current_playlist(playlist)
            # Before the channels are shown, so favorites and history are already in place.
            try:
                self.service.rebind_loaded_source(playlist)
            except Exception as exc:
                logger.error("Could not update the saved data of the loaded source: %s", type(exc).__name__)
                # Not error_occurred: the load itself succeeded and must carry on.
                self.save_failed.emit(str(exc))
            try:
                self.service.relink_saved_rows(playlist)
            except Exception as exc:
                logger.error("Could not update saved stream addresses: %s", type(exc).__name__)
                self.save_failed.emit(str(exc))
            self.playlist_loaded.emit(playlist)

    def _on_task_failed(self, task_id: int, message: str) -> None:
        if not self._is_active_task(task_id):
            return
        self._record_load_failure(message)
        self.load_failed.emit(message)
        self.error_occurred.emit(message)

    def _on_task_finished(self, task_id: int) -> None:
        self._workers.pop(task_id, None)
        if self._active_task_id == task_id:
            self._active_task_id = None
            self.loading_finished.emit()
        self._cancelled_task_ids.discard(task_id)

    def _is_active_task(self, task_id: int) -> bool:
        return task_id == self._active_task_id and task_id not in self._cancelled_task_ids
