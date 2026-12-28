import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QLabel,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from core.models import Channel, Playlist, PlaylistReference, PlaylistSourceType, Program, stream_url_rebinder
from ui.controllers.background_tasks import wait_for_background_tasks
from ui.controllers.epg_controller import EPGController
from ui.controllers.favorites_controller import FavoritesController
from ui.controllers.history_controller import HistoryController
from ui.controllers.main_controller import MainController
from ui.controllers.playlist_controller import PlaylistController
from ui.controllers.settings_controller import SettingsController
from ui.dialogs.playlist_manager_dialog import PlaylistManagerDialog
from ui.styles.icons import make_icon
from ui.styles.themes import Themes
from ui.widgets.left_panel import LeftPanel
from ui.widgets.loading_overlay import LoadingOverlay
from ui.widgets.menu_bar import MenuBar
from ui.widgets.notification import NotificationType, NotificationWidget
from ui.widgets.right_panel import RightPanel

logger = logging.getLogger(__name__)

_SHUTDOWN_WAIT_MS = 2000

# Provider xmltv.php guides can be tens of MB; reuse the cached guide until it is this old.
_XTREAM_EPG_REFRESH_INTERVAL = timedelta(hours=12)
_EPG_LOADED_AT_FORMAT = "%Y-%m-%d %H:%M"

_NOTIFICATION_LOG_LEVELS = {
    NotificationType.WARNING: logging.WARNING,
    NotificationType.ERROR: logging.ERROR,
}


class MainWindow(QMainWindow):
    def __init__(
        self,
        main_controller: MainController,
        playlist_controller: PlaylistController,
        epg_controller: EPGController,
        settings_controller: SettingsController,
        favorites_controller: FavoritesController,
        history_controller: HistoryController,
    ):
        super().__init__()
        self.setObjectName("main_window")

        self.main_controller = main_controller
        self.playlist_controller = playlist_controller
        self.epg_controller = epg_controller
        self.settings_controller = settings_controller
        self.favorites_controller = favorites_controller
        self.history_controller = history_controller

        settings = self.settings_controller.settings
        self._theme = settings.theme
        self._current_channel: Channel | None = None
        self._active_playlist_path = settings.last_playlist_identity or settings.last_playlist_path
        self._pending_channel_url = settings.last_channel_url or ""
        self._pending_channel_group = settings.last_channel_group or ""
        self._playlist_loading_active = False
        self._playlist_render_active = False
        self._last_playback_state: tuple[str, str] | None = None

        self._apply_settings_to_window()
        self._init_ui()
        self._connect_signals()
        self._apply_theme()
        self._apply_saved_preferences()
        self._refresh_favorite_button()
        self._refresh_recent_channels()
        self.right_panel.set_source_context("")
        self.main_controller.start()

    def _apply_settings_to_window(self) -> None:
        settings = self.settings_controller.settings
        self.setWindowTitle("Simple IPTV Player")
        self.resize(settings.window_width, settings.window_height)
        self.setMinimumSize(1024, 720)
        self._theme = settings.theme

    def _init_ui(self) -> None:
        self.central_widget = QWidget()
        self.central_widget.setObjectName("content_shell")
        self.setCentralWidget(self.central_widget)

        layout = QVBoxLayout(self.central_widget)
        layout.setContentsMargins(12, 8, 12, 12)
        layout.setSpacing(8)

        self.menu_bar = MenuBar(self)
        self.setMenuBar(self.menu_bar)
        self._setup_toolbar()

        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)

        self.left_panel = LeftPanel()
        self.right_panel = RightPanel()
        volume = self.settings_controller.get_setting("volume", 100)
        is_muted = self.settings_controller.get_setting("is_muted", False)
        self.right_panel.volume_slider.setValue(volume)
        self.right_panel.player_widget.set_volume(volume)
        self.right_panel.player_widget.set_muted(is_muted)
        self.right_panel.set_muted(is_muted)

        self.splitter.addWidget(self.left_panel)
        self.splitter.addWidget(self.right_panel)
        self.splitter.setSizes([390, 960])
        layout.addWidget(self.splitter, stretch=1)

        self.notification = NotificationWidget(self)
        # Keep toasts off the header and control bar (and off the native video surface).
        self.notification.set_anchor(self.right_panel.now_playing_card)
        self.loading_overlay = LoadingOverlay(self.central_widget)
        self.loading_overlay.cancel_requested.connect(self._on_loading_cancel_requested)
        self._sync_loading_overlay_geometry()

    def _setup_toolbar(self) -> None:
        self.toolbar = QToolBar()
        self.toolbar.setObjectName("main_toolbar")
        self.toolbar.setMovable(False)
        self.toolbar.setFloatable(False)
        self.toolbar.setFixedHeight(48)

        self.sources_button = QPushButton("Sources")
        self.sources_button.setProperty("ghost", True)
        self.sources_button.setToolTip("Playlist Manager (Ctrl+P)")
        self.sources_button.setAccessibleName("Sources")
        self.sources_button.setIconSize(QSize(18, 18))
        self.sources_button.clicked.connect(lambda _checked=False: self.menu_bar.playlist_manager_action.trigger())
        self.toolbar.addWidget(self.sources_button)

        self.playlist_status_label = QLabel("No playlist")
        self.playlist_status_label.setObjectName("playlist_status_chip")
        self.playlist_status_label.setProperty("stateTone", "default")
        self.playlist_status_label.setMaximumWidth(260)
        self.epg_status_label = QLabel("EPG not loaded")
        self.epg_status_label.setObjectName("epg_status_chip")
        self.epg_status_label.setProperty("stateTone", "warning")
        self.epg_status_label.setMaximumWidth(260)

        self.toolbar.addWidget(self.playlist_status_label)
        self.toolbar.addWidget(self.epg_status_label)

        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.toolbar.addWidget(spacer)

        self.menu_bar.epg_url_input.setMinimumWidth(160)
        self.toolbar.addWidget(self.menu_bar.epg_url_input)
        self.toolbar.addWidget(self.menu_bar.load_epg_url_button)
        self.addToolBar(self.toolbar)

    def _connect_signals(self) -> None:
        self.playlist_controller.playlist_loaded.connect(self._on_playlist_loaded)
        self.playlist_controller.error_occurred.connect(self._on_playlist_error)
        self.playlist_controller.save_failed.connect(self._on_save_error)
        self.playlist_controller.loading_started.connect(self._on_playlist_loading_started)
        self.playlist_controller.loading_progress.connect(self._on_playlist_loading_progress)
        self.playlist_controller.loading_cancelled.connect(self._on_playlist_loading_cancelled)
        self.playlist_controller.loading_finished.connect(self._on_playlist_loading_finished)

        self.epg_controller.error_occurred.connect(self._on_error)
        self.epg_controller.epg_loaded.connect(self._on_epg_loaded)
        self.epg_controller.loading_started.connect(self._on_epg_loading_started)
        self.epg_controller.loading_progress.connect(self._on_epg_loading_progress)
        self.epg_controller.loading_cancelled.connect(self._on_epg_loading_cancelled)
        self.epg_controller.loading_finished.connect(self._on_epg_loading_finished)

        self.favorites_controller.changed.connect(self._refresh_favorites)
        self.favorites_controller.error_occurred.connect(self._on_save_error)

        self.history_controller.changed.connect(self._refresh_recent_channels)
        self.history_controller.error_occurred.connect(self._on_save_error)
        self.settings_controller.error_occurred.connect(self._on_save_error)

        self.menu_bar.playlist_manager_action.triggered.connect(self._open_playlist_manager)
        self.left_panel.manage_sources_requested.connect(self._open_playlist_manager)
        self.menu_bar.load_epg_file_action.triggered.connect(self._load_epg_file)
        self.menu_bar.load_epg_url_button.clicked.connect(self._load_epg_url)
        self.menu_bar.refresh_epg_action.triggered.connect(self._refresh_epg)
        self.menu_bar.play_on_single_click_action.toggled.connect(self._on_play_on_single_click_changed)
        self.menu_bar.show_now_playing_action.toggled.connect(self._on_show_now_playing_changed)
        self.menu_bar.show_library_panel_action.toggled.connect(self._on_left_panel_visibility_changed)

        self.left_panel.category_combo.currentTextChanged.connect(self._refresh_channel_list)
        self.left_panel.category_combo.currentTextChanged.connect(self._on_category_changed)
        self.left_panel.sort_combo.currentIndexChanged.connect(self._on_sort_mode_changed)
        self.left_panel.search_current_group_checkbox.toggled.connect(self._on_search_scope_changed)
        self.left_panel.tabs.currentChanged.connect(self._on_active_tab_changed)
        self.left_panel.channel_list.channel_activated.connect(self._on_channel_selected)
        self.left_panel.favorites_list.channel_activated.connect(self._on_channel_selected)
        self.left_panel.recent_list.channel_activated.connect(self._on_channel_selected)
        self.left_panel.channel_list.channel_clicked.connect(self._on_channel_clicked)
        self.left_panel.favorites_list.channel_clicked.connect(self._on_channel_clicked)
        self.left_panel.recent_list.channel_clicked.connect(self._on_channel_clicked)
        self.left_panel.search_bar.search_changed.connect(self._refresh_channel_list)
        self.left_panel.search_bar.search_changed.connect(self._on_search_text_changed)
        self.splitter.splitterMoved.connect(self._on_splitter_moved)

        self.right_panel.play_button.clicked.connect(self._on_play_button)
        self.right_panel.stop_button.clicked.connect(self.right_panel.player_widget.stop)
        self.right_panel.retry_button.clicked.connect(self._on_retry_now)
        self.right_panel.mute_button.clicked.connect(self._on_toggle_mute)
        self.right_panel.copy_url_button.clicked.connect(self._on_copy_stream_url)
        self.right_panel.fullscreen_button.clicked.connect(self._on_toggle_fullscreen)
        self.right_panel.info_button.clicked.connect(self._on_channel_info)
        self.right_panel.volume_slider.valueChanged.connect(self._on_volume_changed)
        self.right_panel.favorite_button.clicked.connect(self._on_toggle_favorite)
        self.right_panel.player_widget.playback_state_changed.connect(self._on_playback_state_changed)

    def _apply_theme(self) -> None:
        self.setStyleSheet(Themes.get_dark_theme() if self._theme == "dark" else Themes.get_light_theme())
        if hasattr(self, "left_panel"):
            self.left_panel.set_theme_mode(self._theme)
        if hasattr(self, "right_panel"):
            self.right_panel.set_theme_mode(self._theme)
        if hasattr(self, "sources_button"):
            self.sources_button.setIcon(
                make_icon(
                    "sources",
                    Themes.color(self._theme, "text"),
                    18,
                    disabled_color=Themes.color(self._theme, "faint"),
                )
            )

    def _apply_saved_preferences(self) -> None:
        settings = self.settings_controller.settings
        self.menu_bar.play_on_single_click_action.setChecked(settings.play_on_single_click)
        self.menu_bar.show_now_playing_action.setChecked(settings.show_now_playing_in_list)
        self.menu_bar.show_library_panel_action.setChecked(settings.left_panel_visible)
        self.left_panel.search_current_group_checkbox.setChecked(settings.search_current_category_only)
        self.left_panel.set_sort_mode(settings.channel_sort_mode)
        self.left_panel.tabs.setCurrentIndex(settings.active_tab_index)
        self.left_panel.search_bar.setText(settings.search_text)
        self.menu_bar.epg_url_input.setText(settings.last_epg_url)
        self.splitter.setSizes(list(settings.splitter_sizes))
        self._update_epg_status_label()

    def _favorite_keys(self) -> set[tuple[str, str]]:
        return {channel.identity_key() for channel in self.favorites_controller.get_favorites()}

    def _current_channel_key(self) -> tuple[str, str] | None:
        if not self._current_channel:
            return None
        return self._current_channel.identity_key()

    def _current_programs_for_channels(self, channels: list[Channel]) -> dict[str, Program]:
        if not self.settings_controller.get_setting("show_now_playing_in_list", True):
            return {}
        programs: dict[str, Program] = {}
        for channel in channels:
            if not channel.epg_id:
                continue
            program = self.epg_controller.get_current_program(channel.epg_id)
            if program:
                programs[channel.epg_id] = program
        return programs

    def _current_playlist(self) -> Playlist | None:
        return self.playlist_controller.get_current_playlist()

    def _refresh_channel_list(self, *_args) -> None:
        playlist = self._current_playlist()
        if not playlist:
            self.left_panel.cancel_channel_population()
            self.left_panel.show_loading_state(
                "channels",
                "No playlist loaded",
                "Add or select a playlist to browse channels.",
                action_label="Open Playlist Manager",
            )
            return

        channels = self.playlist_controller.search_channels(
            self.left_panel.search_bar.text(),
            category=self.left_panel.category_combo.currentText() or "All",
            current_category_only=self.left_panel.search_current_group_checkbox.isChecked(),
            sort_mode=self.left_panel.sort_combo.currentData() or "name_asc",
            favorite_keys=self._favorite_keys(),
        )
        self.left_panel.set_channel_results(
            channels,
            current_program_resolver=self._current_programs_for_channels,
            show_now_playing=self.settings_controller.get_setting("show_now_playing_in_list", True),
            favorites=self._favorite_keys(),
            current_channel_key=self._current_channel_key(),
            progress_callback=None if not self._playlist_render_active else self._on_playlist_render_progress,
            completion_callback=None if not self._playlist_render_active else self._on_playlist_render_complete,
        )

    def _refresh_favorites(self, *, refresh_channels: bool = True) -> None:
        favorites = self.favorites_controller.get_favorites()
        program_map = self._current_programs_for_channels(favorites)
        self.left_panel.add_favorites(
            favorites,
            current_programs=program_map,
            show_now_playing=self.settings_controller.get_setting("show_now_playing_in_list", True),
            current_channel_key=self._current_channel_key(),
        )
        if self._current_channel:
            self._refresh_favorite_button()
        if refresh_channels:
            self._refresh_channel_list()

    def _refresh_recent_channels(self) -> None:
        recent = self.history_controller.get_recent_channels(limit=12)
        program_map = self._current_programs_for_channels(recent)
        self.left_panel.add_recent_channels(
            recent,
            current_programs=program_map,
            show_now_playing=self.settings_controller.get_setting("show_now_playing_in_list", True),
            favorites=self._favorite_keys(),
            current_channel_key=self._current_channel_key(),
        )

    def _on_playlist_loading_started(self) -> None:
        self.left_panel.cancel_channel_population()
        self._playlist_loading_active = True
        self._playlist_render_active = False
        self._set_main_interaction_enabled(False)
        self.loading_overlay.show_message("Loading playlist", "Loading playlist source")
        self.right_panel.player_widget.stop()
        self.right_panel.set_playback_state("connecting", "Loading playlist source")
        self.left_panel.show_loading_state(
            "channels",
            "Loading playlist",
            "Fetching channels and validating the source. Results will appear here once parsing finishes.",
        )
        self.show_notification("Loading playlist...", NotificationType.INFO, duration=1200)
        self._set_status_chip(self.playlist_status_label, "Loading playlist...", "warning")

    def _on_playlist_loading_progress(self, message: str) -> None:
        self.loading_overlay.update_detail(message)
        self.right_panel.set_playback_state("connecting", message)
        self.left_panel.show_loading_state("channels", "Loading playlist", message)
        self._set_status_chip(self.playlist_status_label, message, "warning")

    def _clear_pending_channel(self) -> None:
        self._pending_channel_url = ""
        self._pending_channel_group = ""

    def _on_playlist_loading_cancelled(self) -> None:
        self._clear_pending_channel()
        self.left_panel.cancel_channel_population()
        self._playlist_loading_active = False
        self._playlist_render_active = False
        self._sync_playback_chip()
        self.loading_overlay.hide()
        self._set_main_interaction_enabled(True)
        self._set_status_chip(self.playlist_status_label, "Load cancelled", "warning")
        self.left_panel.show_loading_state(
            "channels",
            "Playlist load cancelled",
            "Select a playlist source to try again.",
            action_label="Open Playlist Manager",
        )

    def _on_playlist_loading_finished(self) -> None:
        return

    def _on_playlist_loaded(self, playlist: Playlist) -> None:
        self._active_playlist_path = playlist.source_path
        playlist_name = playlist.source_reference.display_label() if playlist.source_reference else playlist.name
        logger.info(
            "Playlist %r loaded: %s channels in %s categories",
            playlist_name,
            len(playlist.channels),
            len(playlist.categories),
        )
        self._set_status_chip(self.playlist_status_label, "Rendering channels...", "warning")

        self.left_panel.category_combo.blockSignals(True)
        self.left_panel.category_combo.clear()
        self.left_panel.category_combo.addItem("All")
        self.left_panel.category_combo.addItems(playlist.categories)
        target_group = (
            self._pending_channel_group
            or self.settings_controller.get_setting("selected_category", "All")
            or self.settings_controller.get_setting("last_channel_group", "")
        )
        if target_group and target_group in playlist.categories:
            self.left_panel.category_combo.setCurrentText(target_group)
        else:
            self.left_panel.category_combo.setCurrentText("All")
        self.left_panel.category_combo.blockSignals(False)
        self.settings_controller.save_setting(
            "selected_category", self.left_panel.category_combo.currentText() or "All"
        )

        self.right_panel.set_source_context(playlist_name)
        self._playlist_loading_active = False
        self._playlist_render_active = True
        self.loading_overlay.show_message(
            "Rendering playlist",
            f"Rendering channel list (0 / {len(playlist.channels)})",
        )
        self._refresh_channel_list()

    def _persist_playlist_state(self, playlist: Playlist) -> None:
        reference = playlist.source_reference
        if reference is None:
            return
        # Loading may have rebound the source, which rewrites saved settings behind the cache.
        self.settings_controller.reload()
        if reference.source_type == PlaylistSourceType.XTREAM and self._pending_channel_url:
            previous = playlist.replaced_reference or reference
            current = playlist.unmerged_reference or reference
            rebind = stream_url_rebinder(previous.normalized_xtream(), current.normalized_xtream())
            self._pending_channel_url = rebind(self._pending_channel_url)
        self.settings_controller.save_active_playlist(reference)

        existing_reference = self.playlist_controller.get_saved_playlist_by_identity(reference.source_identity)
        if existing_reference:
            reference_name = existing_reference.name
        elif reference.source_type == PlaylistSourceType.URL:
            reference_name = "URL Playlist"
        elif reference.source_type == PlaylistSourceType.XTREAM:
            reference_name = reference.name or "Xtream Source"
        else:
            reference_name = Path(reference.path).name or "Playlist"

        saved_reference = PlaylistReference(
            name=reference_name,
            path=reference.path,
            source_type=reference.source_type,
            xtream=reference.xtream,
        )
        self.playlist_controller.save_playlist_reference(saved_reference)
        self.playlist_controller.update_playlist_metadata(
            saved_reference,
            channel_count=len(playlist.channels),
            last_loaded_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
            last_status="warning" if playlist.parse_warnings else "ready",
            last_error=playlist.parse_warnings[0].message if playlist.parse_warnings else "",
        )

    def _restore_pending_channel(self, playlist: Playlist) -> None:
        if not self._pending_channel_url:
            return
        channel = playlist.get_channel_by_url(self._pending_channel_url)
        self._clear_pending_channel()
        if channel:
            self._play_channel(channel)

    def _on_epg_loading_started(self) -> None:
        self._set_status_chip(self.epg_status_label, "EPG: loading...", "warning")
        self.right_panel.epg_widget.set_loading_state("Refreshing EPG source")

    def _on_epg_loading_progress(self, message: str) -> None:
        self._set_status_chip(self.epg_status_label, f"EPG: {message}", "warning")
        self.right_panel.epg_widget.set_loading_state(message)

    def _on_epg_loading_cancelled(self) -> None:
        self._set_status_chip(self.epg_status_label, "EPG: load cancelled", "warning")
        self.right_panel.epg_widget.set_empty_state(
            "EPG refresh cancelled",
            "The previous guide data remains unchanged.",
        )

    def _on_epg_loading_finished(self) -> None:
        return

    def _on_epg_loaded(self) -> None:
        loaded_at = datetime.now().strftime(_EPG_LOADED_AT_FORMAT)
        if self.epg_controller.last_loaded_xtream_identity:
            self.settings_controller.save_settings(
                {
                    "epg_url": "",
                    "last_epg_path": "",
                    "last_epg_xtream_identity": self.epg_controller.last_loaded_xtream_identity,
                    "last_epg_loaded_at": loaded_at,
                }
            )
            self.menu_bar.epg_url_input.clear()
        elif self.epg_controller.last_loaded_is_url:
            self.settings_controller.save_settings(
                {
                    "epg_url": self.epg_controller.last_loaded_source,
                    "last_epg_path": "",
                    "last_epg_xtream_identity": "",
                    "last_epg_loaded_at": loaded_at,
                }
            )
        else:
            self.settings_controller.save_settings(
                {
                    "last_epg_path": self.epg_controller.last_loaded_source,
                    "epg_url": "",
                    "last_epg_xtream_identity": "",
                    "last_epg_loaded_at": loaded_at,
                }
            )
        self._update_epg_status_label()
        self._refresh_channel_list()
        self._refresh_favorites()
        self._refresh_recent_channels()
        if self._current_channel:
            self._update_epg(self._current_channel.epg_id)
        else:
            self.right_panel.epg_widget.set_empty_state(
                "Guide data ready",
                "Select a channel to see upcoming programming.",
            )
        warning_count = len(self.epg_controller.last_warnings)
        if warning_count:
            self.show_notification(
                f"EPG loaded for {self.epg_controller.loaded_channel_count} channels with {warning_count} warnings",
                NotificationType.WARNING,
            )
        else:
            self.show_notification(
                f"EPG loaded for {self.epg_controller.loaded_channel_count} channels",
                NotificationType.SUCCESS,
            )

    def _on_channel_clicked(self, payload) -> None:
        if self.settings_controller.get_setting("play_on_single_click", False):
            self._on_channel_selected(payload)

    def _on_channel_selected(self, payload) -> None:
        channel = self._extract_channel(payload)
        if channel is None:
            return

        if channel.playlist_path and channel.playlist_path != self._active_playlist_path:
            reference = self.playlist_controller.get_saved_playlist_by_identity(channel.playlist_path)
            logger.info("Channel %.80r belongs to another source; switching playlists first", channel.name)
            self._clear_pending_channel()
            if reference is None:
                self.show_notification("The source for this channel is no longer available.", NotificationType.WARNING)
                return
            # Starting the load may cancel (and clear the pending channel of) a previous load,
            # so the pending channel is set only once this load is the active one.
            self.playlist_controller.load_playlist(reference)
            self._pending_channel_url = channel.url
            self._pending_channel_group = channel.group
            return

        self._play_channel(channel)

    def _play_channel(self, channel: Channel) -> None:
        # Never log channel.url: Xtream stream URLs carry the password in the path.
        logger.info("Playing channel %.80r (group %.80r, epg id %.80r)", channel.name, channel.group, channel.epg_id)
        self._current_channel = channel
        self.left_panel.highlight_channel(channel)
        self._start_player(channel)
        self._refresh_favorite_button()
        self.settings_controller.save_settings(
            {
                "last_channel_url": channel.url,
                "last_channel_group": channel.group,
            }
        )
        if self._active_playlist_path:
            self.history_controller.record_channel(channel, self._active_playlist_path)
        self._update_epg(channel.epg_id)

    def _start_player(self, channel: Channel) -> None:
        # Favorites and history rows do not store the HTTP headers; the loaded playlist has them.
        source = channel
        if not (channel.http_user_agent or channel.http_referrer):
            playlist = self._current_playlist()
            if playlist and channel.playlist_path in ("", self._active_playlist_path):
                source = playlist.get_channel_by_url(channel.url) or channel
        self.right_panel.player_widget.play(
            channel.url, user_agent=source.http_user_agent, referrer=source.http_referrer
        )

    @staticmethod
    def _extract_channel(payload) -> Channel | None:
        if isinstance(payload, Channel):
            return payload
        if isinstance(payload, QListWidgetItem):
            channel = payload.data(Qt.ItemDataRole.UserRole)
            if isinstance(channel, Channel):
                return channel
        return None

    def _update_epg(self, channel_id: str) -> Program | None:
        program = self.epg_controller.get_current_program(channel_id)
        upcoming = self.epg_controller.get_upcoming_programs(channel_id)
        epg_widget = self.right_panel.epg_widget
        if not program and not upcoming:
            if not self.epg_controller.has_guide():
                epg_widget.set_empty_state(
                    "No guide loaded",
                    "Load an XMLTV guide from the EPG menu or the header field.",
                )
            else:
                epg_widget.set_empty_state("No guide data for this channel.", "")
        else:
            epg_widget.set_current_program(program)
            epg_widget.set_upcoming_programs(upcoming)
        current_playlist = self.playlist_controller.get_current_playlist()
        playlist_label = (
            current_playlist.source_reference.display_label()
            if current_playlist and current_playlist.source_reference
            else ""
        )
        self.right_panel.set_now_playing(self._current_channel, program, playlist_label)
        return program

    def _refresh_favorite_button(self) -> None:
        if not self._current_channel:
            self.right_panel.favorite_button.setEnabled(False)
            self.right_panel.set_favorite(False)
            return

        self.right_panel.favorite_button.setEnabled(True)
        is_favorite = self.favorites_controller.is_favorite(self._current_channel)
        self.right_panel.set_favorite(is_favorite)

    def _on_play_button(self) -> None:
        if self._current_channel:
            self._start_player(self._current_channel)
            return
        if self.right_panel.player_widget.current_url:
            self.right_panel.player_widget.play(self.right_panel.player_widget.current_url)
            return
        self.show_notification("No channel selected", NotificationType.WARNING)

    def _on_volume_changed(self, value: int) -> None:
        self.right_panel.player_widget.set_volume(value)
        self.settings_controller.save_setting("volume", value)

    def _on_toggle_mute(self) -> None:
        muted = self.right_panel.player_widget.toggle_mute()
        self.right_panel.set_muted(muted)
        self.settings_controller.save_setting("is_muted", muted)

    def _on_retry_now(self) -> None:
        if self.right_panel.player_widget.retry_now():
            self.show_notification("Retrying current stream", NotificationType.INFO, duration=1500)
            return
        self.show_notification("No stream available to retry", NotificationType.WARNING)

    def _on_copy_stream_url(self) -> None:
        url = self.right_panel.current_stream_url or self.right_panel.player_widget.current_url or ""
        if not url:
            self.show_notification("No stream URL available", NotificationType.WARNING)
            return
        clipboard = QApplication.clipboard()
        assert clipboard is not None  # a running QApplication always has a clipboard
        clipboard.setText(url)
        self.show_notification("Stream URL copied", NotificationType.SUCCESS, duration=1500)

    def _on_toggle_fullscreen(self) -> None:
        if not self.right_panel.player_widget.toggle_fullscreen():
            self.show_notification("Start playback before entering fullscreen", NotificationType.WARNING)

    def _on_channel_info(self) -> None:
        if not self._current_channel:
            self.show_notification("No channel selected", NotificationType.WARNING)
            return
        channel = self._current_channel
        current_playlist = self.playlist_controller.get_current_playlist()
        source_text = (
            current_playlist.source_reference.source_summary()
            if current_playlist and current_playlist.source_reference
            else channel.playlist_path or self._active_playlist_path or "Current source"
        )
        message = "\n".join(
            [
                f"Name: {channel.name}",
                f"Group: {channel.group or 'Uncategorized'}",
                f"Playlist: {source_text}",
                f"URL: {channel.url}",
                f"EPG ID: {channel.epg_id or 'Not set'}",
            ]
        )
        QMessageBox.information(self, "Channel Info", message)

    def _on_toggle_favorite(self) -> None:
        if not self._current_channel:
            return
        changed = self.favorites_controller.toggle(self._current_channel)
        self._refresh_favorite_button()
        if changed:
            self.show_notification("Favorites updated", NotificationType.SUCCESS)

    def _on_sort_mode_changed(self, *_args) -> None:
        if self._playlist_loading_active:
            return
        self.settings_controller.save_setting("channel_sort_mode", self.left_panel.sort_combo.currentData())
        self._refresh_channel_list()

    def _on_category_changed(self, category: str) -> None:
        self.settings_controller.save_setting("selected_category", category or "All")

    def _on_search_text_changed(self, value: str) -> None:
        self.settings_controller.save_setting("search_text", value)

    def _on_search_scope_changed(self, checked: bool) -> None:
        if self._playlist_loading_active:
            return
        self.settings_controller.save_setting("search_current_category_only", checked)
        self._refresh_channel_list()

    def _on_active_tab_changed(self, index: int) -> None:
        self.settings_controller.save_setting("active_tab_index", index)

    def _on_splitter_moved(self, *_args) -> None:
        sizes = tuple(self.splitter.sizes())
        if len(sizes) == 2:
            self.settings_controller.save_setting("splitter_sizes", sizes)

    def _on_left_panel_visibility_changed(self, visible: bool) -> None:
        self.left_panel.setVisible(visible)
        self.settings_controller.save_setting("left_panel_visible", visible)
        if visible:
            self.splitter.setSizes(list(self.settings_controller.settings.splitter_sizes))

    def _on_play_on_single_click_changed(self, checked: bool) -> None:
        self.settings_controller.save_setting("play_on_single_click", checked)

    def _on_show_now_playing_changed(self, checked: bool) -> None:
        if self._playlist_loading_active:
            return
        self.settings_controller.save_setting("show_now_playing_in_list", checked)
        self._refresh_channel_list()
        self._refresh_favorites()
        self._refresh_recent_channels()

    def _on_playback_state_changed(self, state: str, detail: str) -> None:
        self._last_playback_state = (state, detail)
        self.right_panel.set_playback_state(state, detail)

    def _sync_playback_chip(self) -> None:
        # Playlist loading overrides the chip with "connecting"; restore the player's real state.
        state, detail = self._last_playback_state or (self.right_panel.player_widget.current_state, "")
        self.right_panel.set_playback_state(state, detail)

    def _open_playlist_manager(self) -> None:
        dialog = PlaylistManagerDialog(self)
        dialog.set_playlist_validator(self.playlist_controller.validate_playlist_reference_detailed)
        dialog.set_playlist_tester(self.playlist_controller.test_playlist_reference)
        dialog.set_playlists(self.playlist_controller.get_saved_playlists())
        dialog.set_active_playlist(self._active_playlist_path)
        dialog.playlist_selected.connect(self._on_playlist_selected_from_manager)
        if dialog.exec():
            self._save_playlists_from_dialog(dialog.get_playlists())

    def _save_playlists_from_dialog(self, playlists: list[PlaylistReference]) -> None:
        self.playlist_controller.import_playlists(
            playlists,
            active_playlist_path=self._active_playlist_path,
        )

    def _on_playlist_selected_from_manager(self, reference: PlaylistReference) -> None:
        self._clear_pending_channel()
        self.playlist_controller.load_playlist(reference)

    def _load_epg_file(self) -> None:
        path, _ = QFileDialog.getOpenFileName(
            self,
            "Open EPG File",
            "",
            "XMLTV Files (*.xml *.xml.gz *.gz);;All Files (*)",
        )
        if not path:
            return
        self.epg_controller.load_epg_file(path)

    def _load_epg_url(self) -> None:
        url = self.menu_bar.epg_url_input.text().strip()
        if not url:
            # An empty field on an Xtream source switches back to the provider's own guide.
            if self._load_xtream_epg():
                return
            self.show_notification("Enter an EPG URL", NotificationType.WARNING)
            return
        self.epg_controller.load_epg_url(url)

    def _refresh_epg(self) -> None:
        last_epg_path = self.settings_controller.get_setting("last_epg_path", "")
        last_epg_url = self.settings_controller.get_setting("last_epg_url", "")
        if last_epg_path:
            self.epg_controller.load_epg_file(last_epg_path)
            return
        if last_epg_url:
            self.epg_controller.load_epg_url(last_epg_url)
            return
        if self._load_xtream_epg():
            return
        self.show_notification("No previous EPG source to refresh", NotificationType.WARNING)

    def _active_xtream_reference(self) -> PlaylistReference | None:
        playlist = self._current_playlist()
        reference = playlist.source_reference if playlist else None
        if reference is None or reference.source_type != PlaylistSourceType.XTREAM:
            return None
        return reference

    def _load_xtream_epg(self) -> bool:
        reference = self._active_xtream_reference()
        if reference is None:
            return False
        return self.epg_controller.load_epg_xtream(reference.normalized_xtream(), reference.source_identity)

    def _auto_load_xtream_epg(self) -> None:
        """Load the provider guide for an Xtream source unless a manual guide is configured."""
        reference = self._active_xtream_reference()
        if reference is None:
            return
        if self.settings_controller.get_setting("last_epg_path", "") or self.settings_controller.get_setting(
            "last_epg_url", ""
        ):
            return
        if (
            self.settings_controller.get_setting("last_epg_xtream_identity", "") == reference.source_identity
            and self._epg_cache_is_fresh()
        ):
            return
        self._load_xtream_epg()

    def _epg_cache_is_fresh(self) -> bool:
        loaded_at = self.settings_controller.get_setting("last_epg_loaded_at", "")
        try:
            loaded = datetime.strptime(loaded_at, _EPG_LOADED_AT_FORMAT)
        except ValueError:
            return False
        return datetime.now() - loaded < _XTREAM_EPG_REFRESH_INTERVAL

    def _update_epg_status_label(self) -> None:
        loaded_at = self.settings_controller.get_setting("last_epg_loaded_at", "")
        if loaded_at:
            text = f"EPG: updated {loaded_at}"
            tone = "success"
        else:
            text = "EPG not loaded"
            tone = "warning"
        self._set_status_chip(self.epg_status_label, text, tone)

    @staticmethod
    def _set_status_chip(label: QLabel, text: str, tone: str) -> None:
        label.setProperty("stateTone", tone)
        style = label.style()
        assert style is not None  # a constructed widget always has a style
        style.unpolish(label)
        style.polish(label)
        # Measure the chip chrome (padding, border, margin) from the polished style so the
        # ellipsis is computed for the real text width and never clipped.
        label.setText(text)
        metrics = label.fontMetrics()
        chrome = max(0, label.sizeHint().width() - metrics.horizontalAdvance(text))
        text_width = max(0, label.maximumWidth() - chrome)
        label.setText(metrics.elidedText(text, Qt.TextElideMode.ElideRight, text_width))
        label.setToolTip(text)

    def _on_playlist_error(self, message: str) -> None:
        # Only a failure in the load phase abandons the load the pending channel waits for;
        # errors during render (e.g. persisting state) must not drop it.
        if self._playlist_loading_active:
            self._clear_pending_channel()
        self._on_error(message)

    def _on_error(self, message: str) -> None:
        was_loading_playlist = self._playlist_loading_active or self._playlist_render_active
        self.left_panel.cancel_channel_population()
        self._playlist_loading_active = False
        self._playlist_render_active = False
        if was_loading_playlist:
            self._sync_playback_chip()
        self.loading_overlay.hide()
        self._set_main_interaction_enabled(True)
        self.show_notification(message, NotificationType.ERROR)

    def _on_save_error(self, message: str) -> None:
        # A failed save must not disturb a load or render that is in progress, unlike _on_error.
        self.show_notification(message, NotificationType.ERROR)

    def show_notification(
        self,
        message: str,
        type: NotificationType = NotificationType.INFO,
        duration: int = 3000,
    ) -> None:
        logger.log(_NOTIFICATION_LOG_LEVELS.get(type, logging.INFO), "Notification shown (%s): %s", type.name, message)
        self.notification.show_message(message, type, duration=duration)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key.Key_Space:
            self._on_play_button()
            event.accept()
            return
        if key == Qt.Key.Key_M and not mods:
            self._on_toggle_mute()
            event.accept()
            return
        if key == Qt.Key.Key_F and not mods:
            self._on_toggle_fullscreen()
            event.accept()
            return
        if key == Qt.Key.Key_L and mods == Qt.KeyboardModifier.ControlModifier:
            self.left_panel.focus_search()
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event) -> None:
        # Read before shutdown releases the player and may leave fullscreen.
        settings: dict[str, object] = {}
        self._run_close_step("read settings", lambda: settings.update(self._settings_snapshot()))
        self._run_close_step("stop player", self.right_panel.player_widget.shutdown)
        self._run_close_step("cancel playlist load", self.playlist_controller.cancel_loading)
        self._run_close_step("cancel guide load", self.epg_controller.cancel_loading)
        self._run_close_step("save settings", lambda: self.settings_controller.save_settings(settings, displayed=True))
        # BackgroundTask.run only emits signals, so waiting here cannot deadlock on the GUI thread.
        self._run_close_step("wait for background work", lambda: wait_for_background_tasks(_SHUTDOWN_WAIT_MS))
        super().closeEvent(event)

    def _settings_snapshot(self) -> dict[str, object]:
        player_widget = self.right_panel.player_widget
        is_muted = player_widget.is_muted()
        return {
            "theme": self._theme,
            "window_width": self.width(),
            "window_height": self.height(),
            "is_muted": is_muted,
            "splitter_sizes": tuple(self.splitter.sizes()),
            "active_tab_index": self.left_panel.tabs.currentIndex(),
            "selected_category": self.left_panel.category_combo.currentText() or "All",
            "search_text": self.left_panel.search_bar.text(),
            "left_panel_visible": self.left_panel.isVisible(),
        }

    @staticmethod
    def _run_close_step(description: str, step: Callable[[], object]) -> None:
        try:
            step()
        except Exception as exc:
            # str(exc) may echo a stream URL, so only the type is logged.
            logger.warning("Could not %s while closing: %s", description, type(exc).__name__)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._sync_loading_overlay_geometry()

    def _sync_loading_overlay_geometry(self) -> None:
        if hasattr(self, "loading_overlay") and hasattr(self, "central_widget"):
            self.loading_overlay.setGeometry(self.central_widget.rect())

    def _set_main_interaction_enabled(self, enabled: bool) -> None:
        self.toolbar.setEnabled(enabled)
        self.left_panel.setEnabled(enabled)
        self.right_panel.control_bar.setEnabled(enabled)

    def _on_loading_cancel_requested(self) -> None:
        self.playlist_controller.cancel_loading(emit_signal=True)
        self.epg_controller.cancel_loading(emit_signal=True)

    def _on_playlist_render_progress(self, loaded_count: int, total_count: int) -> None:
        self.loading_overlay.update_detail(f"Rendering channel list ({loaded_count:,} / {total_count:,})")
        self._set_status_chip(
            self.playlist_status_label,
            f"Rendering {loaded_count:,}/{total_count:,}",
            "warning",
        )

    def _on_playlist_render_complete(self) -> None:
        playlist = self._current_playlist()
        if playlist is None:
            self._playlist_render_active = False
            self._sync_playback_chip()
            self.loading_overlay.hide()
            self._set_main_interaction_enabled(True)
            return

        playlist_name = playlist.source_reference.display_label() if playlist.source_reference else playlist.name
        self._persist_playlist_state(playlist)
        self._refresh_favorites(refresh_channels=False)
        self._refresh_recent_channels()
        self._sync_playback_chip()
        self._restore_pending_channel(playlist)
        self._playlist_render_active = False
        self.loading_overlay.hide()
        self._set_main_interaction_enabled(True)
        self._set_status_chip(
            self.playlist_status_label,
            f"{playlist_name} · {len(playlist.channels)} ch",
            "success",
        )

        warning_count = len(playlist.parse_warnings)
        if warning_count:
            self.show_notification(
                f"Loaded {len(playlist.channels)} channels with {warning_count} warnings",
                NotificationType.WARNING,
            )
        else:
            self.show_notification(f"Loaded {len(playlist.channels)} channels", NotificationType.SUCCESS)
        self._auto_load_xtream_epg()
