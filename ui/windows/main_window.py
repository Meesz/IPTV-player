import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from PyQt6 import sip
from PyQt6.QtCore import QByteArray, QEvent, QPoint, QRect, QSize, Qt, QTimer
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import (
    QAbstractButton,
    QAbstractScrollArea,
    QAbstractSlider,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QFileDialog,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMenuBar,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTextEdit,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from core.bounded_download import is_http_url
from core.errors import RepositoryError
from core.models import (
    ALL_CATEGORIES,
    Channel,
    Playlist,
    PlaylistReference,
    PlaylistSourceType,
    Program,
    category_value,
    stream_url_rebinder,
)
from core.services.epg_service import LOADED_AT_FORMAT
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
from ui.utils.plain_text import literal
from ui.widgets.channel_list_view import ChannelListView
from ui.widgets.left_panel import LeftPanel
from ui.widgets.loading_overlay import LoadingOverlay
from ui.widgets.menu_bar import MenuBar
from ui.widgets.notification import NotificationType, NotificationWidget
from ui.widgets.right_panel import COPY_LOGIN_URL_LABEL, COPY_URL_LABEL, RightPanel

logger = logging.getLogger(__name__)

_SHUTDOWN_WAIT_MS = 2000

# Provider guides can be tens of MB; reuse the cached guide until it is this old.
_PROVIDER_EPG_REFRESH_INTERVAL = timedelta(hours=12)
_NOW_NEXT_INTERVAL_MS = 30_000
# How much of the window's top edge must be on a screen for it to be dragged back by hand.
_REACHABLE_TITLE_WIDTH = 100
_VOLUME_STEP = 5
_NOT_LISTED_MESSAGE = "That channel is no longer listed by this source. Pick another one."

_NOTIFICATION_LOG_LEVELS = {
    NotificationType.WARNING: logging.WARNING,
    NotificationType.ERROR: logging.ERROR,
}


@dataclass
class _Load:
    """A playlist load in progress."""

    shown_before: PlaylistReference | None  # the source on screen when it started
    rendering: bool = False  # False while the source is still being fetched


def _connection(reference: PlaylistReference) -> tuple[str, str]:
    """Where a source's channels come from, including the password that is not part of its identity."""
    password = reference.normalized_xtream().password if reference.source_type == PlaylistSourceType.XTREAM else ""
    return reference.source_identity, password


def _header_source(channel: Channel, playlist: Playlist | None, active_path: str) -> Channel:
    """The entry whose HTTP headers apply: favorites and history rows do not store them."""
    if channel.http_user_agent or channel.http_referrer:
        return channel
    if playlist and channel.playlist_path in ("", active_path):
        return playlist.find_channel(channel.url, channel.name, channel.group) or channel
    return channel


def _advertised_guide(playlist: Playlist) -> str:
    """The first http(s) address in the playlist's url-tvg list, or ""."""
    candidates = re.split(r",(?=\s*https?://)", playlist.epg_url, flags=re.IGNORECASE)
    return next((url.strip() for url in candidates if is_http_url(url.strip())), "")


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
        # Set only when a load is started to play a channel; at startup the saved category wins.
        self._pending_channel_group = ""
        # Tells entries sharing a URL apart. Not stored, so at startup the last of them wins.
        self._pending_channel_name = ""
        self._load: _Load | None = None
        self._focus_before_load: QWidget | None = None
        # The active source was edited, so the channels on screen are those of its old address.
        self._list_is_stale = False
        # Zapping: the last Page Up/Down target and the Recent order it walks through.
        self._zap_key: tuple[str, str] | None = None
        self._recent_walk: list[Channel] = []
        self._last_played: Channel | None = None
        self._previous_channel: Channel | None = None

        self._apply_settings_to_window()
        self._init_ui()
        self._connect_signals()
        self._apply_theme()
        self._apply_saved_preferences()
        self._refresh_favorite_button()
        self._refresh_recent_channels()
        self.right_panel.set_source_context("")
        self._now_next_timer = QTimer(self)
        self._now_next_timer.timeout.connect(self._refresh_now_next)
        self._now_next_timer.start(_NOW_NEXT_INTERVAL_MS)
        app = QApplication.instance()
        assert app is not None  # a window cannot exist without one
        app.installEventFilter(self)
        self.main_controller.start()

    def _apply_settings_to_window(self) -> None:
        settings = self.settings_controller.settings
        self.setWindowTitle("Simple IPTV Player")
        self.setMinimumSize(1024, 720)
        self.resize(settings.window_width, settings.window_height)
        geometry = QByteArray.fromBase64(settings.window_geometry.encode("ascii", "ignore"))
        if not geometry.isEmpty() and self.restoreGeometry(geometry):
            self._ensure_on_screen()
        self._theme = settings.theme

    def _ensure_on_screen(self) -> None:
        """Bring back a window saved on a monitor that is gone or has moved."""
        if self.isMaximized() or self.isFullScreen():
            return
        title_bar = QRect(self.x(), self.y(), self.width(), 40)
        for screen in QApplication.screens():
            if (screen.availableGeometry() & title_bar).width() >= _REACHABLE_TITLE_WIDTH:
                return
        primary = QApplication.primaryScreen()
        if primary is not None:
            self.move(primary.availableGeometry().topLeft())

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
        # Top right over the menu bar and toolbar, clear of the guide and the video.
        self.notification.set_header(self.toolbar)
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

        for chip in (self.playlist_status_label, self.epg_status_label):
            chip.setTextFormat(Qt.TextFormat.PlainText)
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
        self.playlist_controller.load_failed.connect(self._on_playlist_load_failed)
        self.playlist_controller.error_occurred.connect(self._show_error)
        self.playlist_controller.save_failed.connect(self._show_error)
        self.playlist_controller.loading_started.connect(self._on_playlist_loading_started)
        self.playlist_controller.loading_progress.connect(self._on_playlist_loading_progress)
        self.playlist_controller.loading_cancelled.connect(self._on_playlist_loading_cancelled)

        self.epg_controller.error_occurred.connect(self._on_epg_error)
        self.epg_controller.epg_loaded.connect(self._on_epg_loaded)
        self.epg_controller.loading_started.connect(self._on_epg_loading_started)
        self.epg_controller.loading_progress.connect(self._on_epg_loading_progress)
        self.epg_controller.loading_cancelled.connect(self._restore_guide_view)

        self.favorites_controller.changed.connect(self._refresh_favorites)
        self.favorites_controller.error_occurred.connect(self._show_error)

        self.history_controller.changed.connect(self._refresh_recent_channels)
        self.history_controller.error_occurred.connect(self._show_error)
        self.settings_controller.error_occurred.connect(self._show_error)

        for action in (
            self.menu_bar.playlist_manager_action,
            self.menu_bar.load_epg_file_action,
            self.menu_bar.refresh_epg_action,
        ):
            action.setAutoRepeat(False)
        self.menu_bar.playlist_manager_action.triggered.connect(self._open_playlist_manager)
        self.menu_bar.load_epg_file_action.triggered.connect(self._load_epg_file)
        self.menu_bar.load_epg_url_button.clicked.connect(self._load_epg_url)
        self.menu_bar.refresh_epg_action.triggered.connect(self._refresh_epg)
        self.menu_bar.play_on_single_click_action.toggled.connect(self._on_play_on_single_click_changed)
        self.menu_bar.show_now_playing_action.toggled.connect(self._on_show_now_playing_changed)
        self.menu_bar.show_library_panel_action.toggled.connect(self._on_left_panel_visibility_changed)

        self.left_panel.category_combo.currentIndexChanged.connect(self._refresh_channel_list)
        self.left_panel.category_combo.currentIndexChanged.connect(self._on_category_changed)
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
        self.right_panel.player_widget.playback_state_changed.connect(self.right_panel.set_playback_state)
        self._connect_library_signals()

    def _connect_library_signals(self) -> None:
        self.menu_bar.theme_group.triggered.connect(self._on_theme_chosen)
        self.epg_controller.stale_load_finished.connect(self._update_epg_status_label)
        self.left_panel.manage_sources_requested.connect(self._open_playlist_manager)
        self.left_panel.clear_filters_requested.connect(self._clear_filters)
        self.right_panel.player_widget.volume_step_requested.connect(self._step_volume)
        for view in (self.left_panel.channel_list, self.left_panel.favorites_list, self.left_panel.recent_list):
            view.menu_requested.connect(partial(self._show_channel_menu, view))

    def _apply_theme(self) -> None:
        scale = Themes.font_scale(QApplication.font())
        self.setStyleSheet(Themes.stylesheet(self._theme, scale))
        self.left_panel.set_theme_mode(self._theme, scale)
        self.right_panel.set_theme_mode(self._theme, scale)
        self.sources_button.setIcon(
            make_icon(
                "sources",
                Themes.color(self._theme, "text"),
                18,
                disabled_color=Themes.color(self._theme, "faint"),
            )
        )
        self.toolbar.setFixedHeight(round(48 * scale))
        self.sources_button.ensurePolished()
        for chip in (self.playlist_status_label, self.epg_status_label):
            chip.setFixedHeight(self.sources_button.sizeHint().height())
            if text := chip.property("fullText"):  # elided again for the new font
                self._set_status_chip(chip, text, chip.property("stateTone"))

    def event(self, event: QEvent | None) -> bool:
        if event is not None and event.type() == QEvent.Type.ApplicationFontChange:
            self._apply_theme()
        return super().event(event)

    def _on_theme_chosen(self, action: QAction) -> None:
        self._theme = action.data()
        self.settings_controller.save_setting("theme", self._theme)
        self._apply_theme()

    def _apply_saved_preferences(self) -> None:
        settings = self.settings_controller.settings
        self.menu_bar.theme_actions.get(self._theme, self.menu_bar.theme_actions["dark"]).setChecked(True)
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

    def _read[T](self, read: Callable[[], T], fallback: T, what: str) -> T:
        """A failed database read is reported, and whatever was being shown goes on without it."""
        try:
            return read()
        except RepositoryError as exc:
            logger.warning("Could not read the %s: %s", what, exc)
            self._show_error(f"Could not read your {what}. Check free disk space, then restart the app.")
            return fallback

    def _favorites(self) -> list[Channel]:
        return self._read(self.favorites_controller.get_favorites, [], "favorites")

    def _is_favorite(self, channel: Channel) -> bool:
        return self._read(partial(self.favorites_controller.is_favorite, channel), False, "favorites")

    def _recent(self, limit: int) -> list[Channel]:
        return self._read(partial(self.history_controller.get_recent_channels, limit=limit), [], "watch history")

    def _favorite_keys(self) -> set[tuple[str, str]]:
        return {channel.identity_key() for channel in self._favorites()}

    def _current_channel_key(self) -> tuple[str, str] | None:
        if not self._current_channel:
            return None
        return self._current_channel.identity_key()

    def _current_programs_for_channels(self, channels: list[Channel]) -> dict[str, Program]:
        if not self.settings_controller.get_setting("show_now_playing_in_list", True):
            return {}
        programs: dict[str, Program] = {}
        try:
            for channel in channels:
                if not channel.epg_id:
                    continue
                program = self.epg_controller.get_current_program(channel.epg_id)
                if program:
                    programs[channel.epg_id] = program
        except RepositoryError as exc:
            logger.warning("Could not read the guide: %s", exc)
        return programs

    def _current_playlist(self) -> Playlist | None:
        return self.playlist_controller.get_current_playlist()

    def _selected_category(self) -> str:
        return self.left_panel.category_combo.currentData() or ALL_CATEGORIES

    def _refresh_channel_list(self, *_args, report_render: bool = False, keep_scroll: bool = False) -> None:
        playlist = self._current_playlist()
        if not playlist:
            if self._load is not None:
                return  # keep the loading message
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
            category=self._selected_category(),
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
            progress_callback=self._on_playlist_render_progress if report_render else None,
            completion_callback=self._on_playlist_render_complete if report_render else None,
            reveal_current=report_render,  # a playlist just opened: show what is playing
            keep_scroll=keep_scroll,
        )

    def _refresh_favorites(self, *, refresh_channels: bool = True) -> None:
        favorites = self._favorites()
        program_map = self._current_programs_for_channels(favorites)
        sources: list[PlaylistReference] = self._read(
            self.playlist_controller.get_saved_playlists, [], "playlist library"
        )
        self.left_panel.add_favorites(
            favorites,
            current_programs=program_map,
            show_now_playing=self.settings_controller.get_setting("show_now_playing_in_list", True),
            current_channel_key=self._current_channel_key(),
            source_names={source.source_identity: source.display_label() for source in sources},
        )
        if self._current_channel:
            self._refresh_favorite_button()
        self.left_panel.set_favorite_keys({channel.identity_key() for channel in favorites})
        # Only this order depends on the favorites; every other one just needs the new stars.
        if refresh_channels and self.left_panel.sort_combo.currentData() == "favorites_first":
            self._refresh_channel_list(keep_scroll=True)

    def _refresh_recent_channels(self) -> None:
        recent = self._recent(12)
        program_map = self._current_programs_for_channels(recent)
        self.left_panel.add_recent_channels(
            recent,
            current_programs=program_map,
            show_now_playing=self.settings_controller.get_setting("show_now_playing_in_list", True),
            favorites=self._favorite_keys(),
            current_channel_key=self._current_channel_key(),
        )

    def _on_playlist_loading_started(self) -> None:
        # Playback and the list on screen stay as they are until another source has loaded.
        playlist = self._current_playlist()
        self._load = _Load(shown_before=playlist.source_reference if playlist else None)
        self._focus_before_load = self.focusWidget()  # disabling its panel moves the focus away
        self._set_main_interaction_enabled(False)
        self.right_panel.player_widget.set_video_covered(True)
        self.loading_overlay.show_message("Loading playlist", "Loading playlist source")
        if playlist is None:
            self.left_panel.show_loading_state(
                "channels",
                "Loading playlist",
                "Fetching channels and validating the source. Results will appear here once parsing finishes.",
            )
        self.show_notification("Loading playlist...", NotificationType.INFO, duration=1200)
        self._set_status_chip(self.playlist_status_label, "Loading playlist...", "warning")

    def _on_playlist_loading_progress(self, message: str) -> None:
        self.loading_overlay.update_detail(message)
        if self._current_playlist() is None:
            self.left_panel.show_loading_state("channels", "Loading playlist", message)
        self._set_status_chip(self.playlist_status_label, message, "warning")

    def _clear_pending_channel(self) -> None:
        self._pending_channel_url = ""
        self._pending_channel_group = ""
        self._pending_channel_name = ""

    def _end_load(self) -> None:
        self._load = None
        self.loading_overlay.hide()
        self.right_panel.player_widget.set_video_covered(False)
        # Still showing means nothing followed: leave fullscreen so the window's message is seen.
        self.right_panel.player_widget.end_notice()
        self._set_main_interaction_enabled(True)
        focus, self._focus_before_load = self._focus_before_load, None
        if focus is not None and not sip.isdeleted(focus) and focus.isVisible():
            focus.setFocus()

    def _abandon_load(self, title: str, detail: str, chip: str) -> None:
        """After a failed or cancelled load, show what was there before, or why there is nothing."""
        self._clear_pending_channel()
        self._end_load()
        if self._list_is_stale:
            self._drop_stale_list()
        playlist = self._current_playlist()
        if playlist:
            self._show_playlist_chip(playlist)
            return
        self._set_status_chip(self.playlist_status_label, chip, "warning")
        self.left_panel.show_loading_state("channels", title, detail, action_label="Open Playlist Manager")

    def _on_playlist_load_failed(self, message: str) -> None:
        self._abandon_load("Could not load playlist", message, "Load failed")

    def _on_playlist_loading_cancelled(self) -> None:
        self._abandon_load("Playlist load cancelled", "Select a playlist source to try again.", "Load cancelled")

    def _drop_stale_list(self) -> None:
        """Clear the channels of the old address: what is starred or played must belong to the library."""
        self._list_is_stale = False
        self.playlist_controller.unload_current_playlist()
        self._release_current_channel()
        self.left_panel.cancel_channel_population()
        self.left_panel.channel_list.clear_channels()
        self.right_panel.set_source_context("")

    def _show_playlist_chip(self, playlist: Playlist) -> None:
        name = playlist.source_reference.display_label() if playlist.source_reference else playlist.name
        self._set_status_chip(self.playlist_status_label, f"{name} · {len(playlist.channels)} ch", "success")

    def _release_current_channel(self) -> None:
        """Stop and forget the playing channel: it belongs to a source that is no longer shown."""
        player = self.right_panel.player_widget
        player.stop()
        player.current_url = None
        self._current_channel = None
        self.left_panel.set_current_channel(None)
        self.right_panel.epg_widget.clear()
        self._refresh_favorite_button()

    def _carry_over_channel(self, channel: Channel, playlist: Playlist) -> Channel:
        """``channel`` as the reloaded source knows it; the stream that is playing is left alone."""
        url = channel.url
        before = self._load.shown_before if self._load else None
        reference = playlist.source_reference
        if before and reference and reference.source_type == PlaylistSourceType.XTREAM and before.xtream:
            # The address or password in the stream URL may have changed.
            url = stream_url_rebinder(before.normalized_xtream(), reference.normalized_xtream())(url)
        # A playlist at a new address or with a new password lists the channel under a new URL.
        found = playlist.locate(url, channel.name, channel.group)
        return found or replace(channel, url=url, playlist_path=playlist.source_path)

    def _carry_over_remembered(self, playlist: Playlist) -> None:
        """Zapping and "previous channel" keep their own copies of this source's channels."""
        replaced = playlist.replaced_reference
        identities = {playlist.source_path, replaced.source_identity if replaced else playlist.source_path}

        def follow(channel: Channel) -> Channel:
            return self._carry_over_channel(channel, playlist) if channel.playlist_path in identities else channel

        remembered = (self._current_channel, self._last_played, *self._recent_walk)
        zapped = next((c for c in remembered if c and c.identity_key() == self._zap_key), None)
        if zapped:
            self._zap_key = follow(zapped).identity_key()
        self._last_played = follow(self._last_played) if self._last_played else None
        self._previous_channel = follow(self._previous_channel) if self._previous_channel else None
        self._recent_walk = [follow(channel) for channel in self._recent_walk]

    def _on_playlist_loaded(self, playlist: Playlist) -> None:
        replaced = playlist.replaced_reference
        same_source = self._active_playlist_path in (
            playlist.source_path,
            replaced.source_identity if replaced else playlist.source_path,
        )
        self._list_is_stale = False
        self._carry_over_remembered(playlist)
        if self._current_channel:
            if same_source:
                before_url = self._current_channel.url
                self._current_channel = self._carry_over_channel(self._current_channel, playlist)
                source = _header_source(self._current_channel, playlist, playlist.source_path)
                self.right_panel.player_widget.update_source(
                    before_url,
                    self._current_channel.url,
                    user_agent=source.http_user_agent,
                    referrer=source.http_referrer,
                )
                if self._current_channel.url != before_url:  # what the next start resumes
                    self.settings_controller.save_settings(
                        {
                            "last_channel_url": self._current_channel.url,
                            "last_channel_group": self._current_channel.group,
                        }
                    )
            else:
                self._release_current_channel()
        # A guide still downloading for another source must not replace this one's.
        guide_owner = self.epg_controller.last_loaded_xtream_identity
        if self.epg_controller.is_loading and guide_owner not in ("", playlist.source_path):
            self.epg_controller.cancel_loading(emit_signal=True)
        self._active_playlist_path = playlist.source_path
        playlist_name = playlist.source_reference.display_label() if playlist.source_reference else playlist.name
        logger.info(
            "Playlist %r loaded: %s channels in %s categories",
            playlist_name,
            len(playlist.channels),
            len(playlist.categories),
        )
        self._set_status_chip(self.playlist_status_label, "Rendering channels...", "warning")

        combo = self.left_panel.category_combo
        combo.blockSignals(True)
        combo.clear()
        combo.addItem(ALL_CATEGORIES, ALL_CATEGORIES)
        for group in playlist.categories:
            combo.addItem(f"{group} (group)" if group == ALL_CATEGORIES else group, category_value(group))
        if self._pending_channel_group:
            target = category_value(self._pending_channel_group)
        else:
            target = self.settings_controller.get_setting("selected_category", ALL_CATEGORIES)
        combo.setCurrentIndex(max(0, combo.findData(target)))
        combo.blockSignals(False)
        self.settings_controller.save_setting("selected_category", self._selected_category())

        if self._current_channel is None:
            self.right_panel.set_source_context(playlist_name)
        if self._load is None:
            self._load = _Load(shown_before=None)
        self._load.rendering = True
        self.loading_overlay.show_message(
            "Rendering playlist",
            f"Rendering channel list (0 / {len(playlist.channels)})",
        )
        self._refresh_channel_list(report_render=True)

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
        channel = playlist.locate(self._pending_channel_url, self._pending_channel_name, self._pending_channel_group)
        if channel and self._zap_key == (self._pending_channel_url, playlist.source_path):
            self._zap_key = channel.identity_key()  # the walk goes on from its new URL
        self._clear_pending_channel()
        if channel:
            self.right_panel.player_widget.end_notice(keep_fullscreen=True)
            self._play_channel(channel)
        else:
            self.show_notification(_NOT_LISTED_MESSAGE, NotificationType.WARNING)

    def _on_epg_loading_started(self) -> None:
        self._set_status_chip(self.epg_status_label, "EPG: loading...", "warning")
        self.right_panel.epg_widget.set_loading_state("Refreshing EPG source")

    def _on_epg_loading_progress(self, message: str) -> None:
        self._set_status_chip(self.epg_status_label, f"EPG: {message}", "warning")
        self.right_panel.epg_widget.set_loading_state(message)

    def _restore_guide_view(self) -> None:
        """A guide load that did not finish leaves the guide as it was."""
        self._update_epg_status_label()
        if self._current_channel:
            self._update_epg(self._current_channel.epg_id)
        else:
            self.right_panel.epg_widget.clear()

    def _on_epg_error(self, message: str) -> None:
        self._restore_guide_view()
        self._show_error(message)

    def _refresh_now_next(self) -> None:
        """Move now/next on: only the playing channel and the rows on screen are looked up."""
        if self._load is not None or self.epg_controller.is_loading:
            return
        try:
            self.left_panel.refresh_visible_programs(self._current_programs_for_channels)
            if self._current_channel:
                self._update_epg(self._current_channel.epg_id)
        except RepositoryError as exc:
            logger.warning("Could not refresh the guide: %s", exc)

    def _on_epg_loaded(self) -> None:
        loaded_at = datetime.now().strftime(LOADED_AT_FORMAT)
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
        self._refresh_guide()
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

    def _refresh_guide(self) -> None:
        self.left_panel.update_guide(
            self._current_programs_for_channels,
            self.settings_controller.get_setting("show_now_playing_in_list", True),
        )

    def _on_channel_clicked(self, payload) -> None:
        if self.settings_controller.get_setting("play_on_single_click", False):
            self._on_channel_selected(payload)

    def _on_channel_selected(self, payload) -> None:
        channel = self._extract_channel(payload)
        if channel is None:
            return

        if channel.playlist_path and channel.playlist_path != self._active_playlist_path:
            reference = self._read(
                partial(self.playlist_controller.get_saved_playlist_by_identity, channel.playlist_path),
                None,
                "playlist library",
            )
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
            self._pending_channel_name = channel.name
            player = self.right_panel.player_widget
            if player.is_fullscreen and self._load is not None:
                player.show_notice(f"Loading {reference.display_label()}")
            return

        playlist = self._current_playlist()
        if playlist and channel.playlist_path == playlist.source_path and not playlist.lists(channel.url, channel.name):
            # A saved or remembered entry whose address the source has since changed or reused.
            listed = playlist.locate(channel.url, channel.name, channel.group)
            if listed is None:
                self.show_notification(_NOT_LISTED_MESSAGE, NotificationType.WARNING)
                return
            channel = listed

        self._play_channel(channel)

    def _play_channel(self, channel: Channel) -> None:
        # Never log channel.url: Xtream stream URLs carry the password in the path.
        logger.info("Playing channel %.80r (group %.80r, epg id %.80r)", channel.name, channel.group, channel.epg_id)
        self._current_channel = channel
        if self._last_played and self._last_played.identity_key() != channel.identity_key():
            self._previous_channel = self._last_played
        self._last_played = channel
        if channel.identity_key() != self._zap_key:
            self._zap_key, self._recent_walk = None, []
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
        self.left_panel.highlight_channel(channel)  # after history, so Recent already has the row
        self._update_epg(channel.epg_id)

    def _start_player(self, channel: Channel) -> None:
        # Favorites and history rows do not store the HTTP headers; the loaded playlist has them.
        source = _header_source(channel, self._current_playlist(), self._active_playlist_path)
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
        program, upcoming, has_guide = None, [], False
        try:
            program = self.epg_controller.get_current_program(channel_id)
            upcoming = self.epg_controller.get_upcoming_programs(channel_id)
            has_guide = bool(program or upcoming) or self.epg_controller.has_guide()
        except RepositoryError as exc:
            logger.warning("Could not read the guide: %s", exc)
        epg_widget = self.right_panel.epg_widget
        if not program and not upcoming:
            if not has_guide:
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
        self.right_panel.set_now_playing(
            self._current_channel,
            program,
            playlist_label,
            url_has_login=bool(self._current_channel and self._has_login(self._current_channel)),
        )
        return program

    def _refresh_favorite_button(self) -> None:
        if not self._current_channel:
            self.right_panel.favorite_button.setEnabled(False)
            self.right_panel.set_favorite(False)
            return

        self.right_panel.favorite_button.setEnabled(True)
        self.right_panel.set_favorite(self._is_favorite(self._current_channel))

    def _on_play_button(self) -> None:
        highlighted = self.left_panel.current_list().highlighted_channel()
        if (
            highlighted
            and highlighted.identity_key() != self._current_channel_key()
            and self.right_panel.player_widget.current_state in ("idle", "error")
        ):
            self._on_channel_selected(highlighted)
            return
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
        channel = self._current_channel
        self._copy_stream_url(url, has_login=bool(channel and self._has_login(channel)))

    def _has_login(self, channel: Channel) -> bool:
        """Whether the stream address carries the user's login (Xtream puts it in the path)."""
        # Source identities start with their type, so this holds for removed sources too.
        return (channel.playlist_path or self._active_playlist_path).startswith("xtream::")

    def _copy_stream_url(self, url: str, *, has_login: bool) -> None:
        clipboard = QApplication.clipboard()
        assert clipboard is not None  # a running QApplication always has a clipboard
        clipboard.setText(url)
        message = "Stream URL copied (contains your login)" if has_login else "Stream URL copied"
        self.show_notification(message, NotificationType.SUCCESS, duration=1500)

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
        QMessageBox.information(self, "Channel Info", literal(message))

    def _on_toggle_favorite(self) -> None:
        if self._current_channel:
            self._toggle_favorite(self._current_channel)

    def _toggle_favorite(self, channel: Channel) -> None:
        changed = self._read(partial(self.favorites_controller.toggle, channel), False, "favorites")
        self._refresh_favorite_button()
        if changed:
            self.show_notification("Favorites updated", NotificationType.SUCCESS)

    def _show_channel_menu(self, view: ChannelListView, channel: Channel | None, position: QPoint) -> None:
        menu = QMenu(self)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        def add(text: str, run: Callable[[], object]) -> None:
            action = QAction(text, menu)
            action.triggered.connect(lambda _checked=False: run())
            menu.addAction(action)

        if channel is not None:
            add("Play", partial(self._on_channel_selected, channel))
            favorite = self._is_favorite(channel)
            add("Remove from favorites" if favorite else "Add to favorites", partial(self._toggle_favorite, channel))
            has_login = self._has_login(channel)
            copy_text = COPY_LOGIN_URL_LABEL if has_login else COPY_URL_LABEL
            add(copy_text, partial(self._copy_stream_url, channel.url, has_login=has_login))
        if view is self.left_panel.recent_list:
            menu.addSeparator()
            add("Clear history", self._clear_history)
        if not menu.isEmpty():
            menu.popup(position)

    def _clear_history(self) -> None:
        answer = QMessageBox.question(
            self,
            "Clear history",
            "Remove every channel from your watch history? Favorites are not affected.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._recent_walk = []
            self.history_controller.clear()

    def _on_sort_mode_changed(self, *_args) -> None:
        if self._load is not None:
            return
        self.settings_controller.save_setting("channel_sort_mode", self.left_panel.sort_combo.currentData())
        self._refresh_channel_list()

    def _on_category_changed(self, _index: int) -> None:
        self.settings_controller.save_setting("selected_category", self._selected_category())

    def _on_search_text_changed(self, value: str) -> None:
        self.settings_controller.save_setting("search_text", value)

    def _clear_filters(self) -> None:
        combo = self.left_panel.category_combo
        combo.blockSignals(True)
        combo.setCurrentIndex(0)
        combo.blockSignals(False)
        self._on_category_changed(0)
        search_bar = self.left_panel.search_bar
        if search_bar.text():
            search_bar.clear()
            search_bar.flush()  # refreshes the list and saves the empty text
        else:
            self._refresh_channel_list()
        search_bar.setFocus()  # the button that had it is gone

    def _on_search_scope_changed(self, checked: bool) -> None:
        if self._load is not None:
            return
        self.settings_controller.save_setting("search_current_category_only", checked)
        self._refresh_channel_list()

    def _on_active_tab_changed(self, index: int) -> None:
        self.settings_controller.save_setting("active_tab_index", index)
        self._refresh_now_next()  # the list just opened may hold programmes that have ended

    def _on_splitter_moved(self, *_args) -> None:
        sizes = tuple(self.splitter.sizes())
        if len(sizes) == 2 and all(sizes):
            self.settings_controller.save_setting("splitter_sizes", sizes)

    def _on_left_panel_visibility_changed(self, visible: bool) -> None:
        self.left_panel.setVisible(visible)
        self.settings_controller.save_setting("left_panel_visible", visible)
        if visible:
            self.splitter.setSizes(list(self.settings_controller.settings.splitter_sizes))

    def _on_play_on_single_click_changed(self, checked: bool) -> None:
        self.settings_controller.save_setting("play_on_single_click", checked)

    def _on_show_now_playing_changed(self, checked: bool) -> None:
        if self._load is not None:
            return
        self.settings_controller.save_setting("show_now_playing_in_list", checked)
        self._refresh_guide()

    def _open_playlist_manager(self) -> None:
        dialog = PlaylistManagerDialog(self)
        dialog.set_playlist_validator(self.playlist_controller.validate_playlist_reference_detailed)
        dialog.set_playlist_tester(self.playlist_controller.test_playlist_reference)
        dialog.set_source_counter(self.playlist_controller.source_data_counts)
        dialog.set_playlist_saver(self._save_playlists_from_dialog)
        dialog.set_playlists(self.playlist_controller.get_saved_playlists())
        dialog.set_active_playlist(self._active_playlist_path)
        chosen: list[PlaylistReference] = []
        dialog.playlist_selected.connect(chosen.append)
        dialog.exec()
        if chosen:
            self._on_playlist_selected_from_manager(chosen[0])
            return
        if self._list_is_stale:
            # The loaded channels still hold the old addresses.
            active = self._saved_active_source()
            if active:
                self._on_playlist_selected_from_manager(active)
            else:
                self._abandon_load(
                    "Could not reload the playlist",
                    "Its source changed and could not be read. Open Playlist Manager and load it again.",
                    "Load failed",
                )

    def _saved_active_source(self) -> PlaylistReference | None:
        return self._read(
            partial(self.playlist_controller.get_saved_playlist_by_identity, self._active_playlist_path),
            None,
            "playlist library",
        )

    def _save_playlists_from_dialog(
        self,
        playlists: list[PlaylistReference],
        previous_identities: dict[str, str],
    ) -> bool:
        before = self._saved_active_source()
        active = self.playlist_controller.import_playlists(
            playlists,
            active_playlist_path=self._active_playlist_path,
            previous_identities=previous_identities,
        )
        if active is None:
            return False
        self._active_playlist_path = active
        after = next((item for item in playlists if item.source_identity == active), None)
        # A source that could not be read before saving counts as changed.
        if before is None:
            changed = after is not None and self._current_playlist() is not None
        else:
            changed = after is not None and _connection(before) != _connection(after)
        if changed:
            self._list_is_stale = True
        # Kept channels of an old address or identity could be played and saved again.
        kept = {item.source_identity for item in playlists}
        remembered = [self._last_played, self._previous_channel, *self._recent_walk]
        if changed or any(channel and channel.playlist_path not in kept for channel in remembered):
            self._previous_channel = self._last_played = None
            self._zap_key, self._recent_walk = None, []
        # Saving may have moved or deleted data and settings behind the caches.
        self.settings_controller.reload()
        self._refresh_favorites()
        self._refresh_recent_channels()
        return True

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
            # An empty field switches back to the guide the source itself offers.
            if self._load_provider_guide():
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
        if self._load_provider_guide():
            return
        self.show_notification("No previous EPG source to refresh", NotificationType.WARNING)

    def _load_provider_guide(self) -> bool:
        """Load the active source's own guide: Xtream's xmltv.php or the playlist's url-tvg."""
        playlist = self._current_playlist()
        reference = playlist.source_reference if playlist else None
        if playlist is None or reference is None:
            return False
        if reference.source_type == PlaylistSourceType.XTREAM:
            return self.epg_controller.load_epg_xtream(reference.normalized_xtream(), reference.source_identity)
        url = _advertised_guide(playlist)
        return bool(url) and self.epg_controller.load_epg_provider(url, reference.source_identity)

    def _auto_load_provider_guide(self) -> None:
        """Load the source's own guide unless the user configured one or a recent copy is cached."""
        playlist = self._current_playlist()
        reference = playlist.source_reference if playlist else None
        if reference is None:
            return
        self.settings_controller.reload()  # a guide save writes its owner itself
        if self.settings_controller.get_setting("last_epg_path", "") or self.settings_controller.get_setting(
            "last_epg_url", ""
        ):
            return
        if self.epg_controller.is_loading and not self.epg_controller.last_loaded_xtream_identity:
            return  # a guide the user has just chosen
        if (
            self.settings_controller.get_setting("last_epg_xtream_identity", "") == reference.source_identity
            and self._epg_cache_is_fresh()
        ):
            return
        self._load_provider_guide()

    def _epg_cache_is_fresh(self) -> bool:
        loaded_at = self.settings_controller.get_setting("last_epg_loaded_at", "")
        try:
            loaded = datetime.strptime(loaded_at, LOADED_AT_FORMAT)
        except ValueError:
            return False
        return datetime.now() - loaded < _PROVIDER_EPG_REFRESH_INTERVAL

    def _update_epg_status_label(self) -> None:
        self.settings_controller.reload()  # a guide save writes its owner itself
        loaded_at = self.settings_controller.get_setting("last_epg_loaded_at", "")
        owner = self.settings_controller.get_setting("last_epg_xtream_identity", "")
        playlist = self._current_playlist()
        if loaded_at and owner and playlist and owner != playlist.source_path:
            text = f"EPG: from another source (updated {loaded_at})"
            tone = "warning"
        elif loaded_at:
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
        label.setProperty("fullText", text)
        label.setText(text)
        metrics = label.fontMetrics()
        chrome = max(0, label.sizeHint().width() - metrics.horizontalAdvance(text))
        text_width = max(0, label.maximumWidth() - chrome)
        label.setText(metrics.elidedText(text, Qt.TextElideMode.ElideRight, text_width))
        label.setToolTip(literal(text))

    def _show_error(self, message: str) -> None:
        # Only a toast: a failure elsewhere must not disturb a playlist load or render.
        self.show_notification(message, NotificationType.ERROR)

    def show_notification(
        self,
        message: str,
        type: NotificationType = NotificationType.INFO,
        duration: int | None = None,
    ) -> None:
        logger.log(_NOTIFICATION_LOG_LEVELS.get(type, logging.INFO), "Notification shown (%s): %s", type.name, message)
        self.notification.show_message(message, type, duration=duration)

    def eventFilter(self, watched, event) -> bool:
        # Installed on the application, so a shortcut is decided before the focused widget can take the
        # key. This is the only place that does so; fullscreen forwards its keys to this window.
        if (
            event.type() == QEvent.Type.KeyPress
            and isinstance(watched, QWidget)
            and watched.window() is self
            and self._handle_key(watched, event)
        ):
            return True
        return super().eventFilter(watched, event)

    def _handle_key(self, receiver: QWidget, event) -> bool:
        # A key the focused widget ignores travels on to its parents, so judge by the focused widget.
        # In fullscreen the keys are forwarded here and whatever holds focus in this window is out of sight.
        fullscreen = self.right_panel.player_widget.is_fullscreen
        focused = receiver if fullscreen else self.focusWidget() or receiver
        if isinstance(focused, QMenuBar) or QApplication.activeModalWidget() or QApplication.activePopupWidget():
            return False
        key = event.key()
        shortcut = self._shortcut_for(focused, key, event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier)
        if shortcut is None:
            return False
        # Only the volume keys repeat: a held zapping key must not start stream after stream.
        repeats = key in (Qt.Key.Key_Up, Qt.Key.Key_Down)
        if (self._load is None or key == Qt.Key.Key_Escape) and (repeats or not event.isAutoRepeat()):
            shortcut()
        return True

    def _shortcut_for(  # noqa: PLR0911  (key dispatch)
        self, focused: QWidget, key: int, mods: Qt.KeyboardModifier
    ) -> Callable[[], object] | None:
        search_bar = self.left_panel.search_bar
        plain = mods == Qt.KeyboardModifier.NoModifier
        if key == Qt.Key.Key_Escape and plain:
            if self._load is not None:
                return self._on_loading_cancel_requested
            return search_bar.clear if focused is search_bar and search_bar.text() else None
        if key == Qt.Key.Key_L and mods == Qt.KeyboardModifier.ControlModifier:
            return self._focus_search
        if key == Qt.Key.Key_Down and plain and focused is search_bar:
            return self._focus_channel_list
        if isinstance(focused, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox)):
            return None
        if mods == Qt.KeyboardModifier.ControlModifier:
            steps = {Qt.Key.Key_Up: 1, Qt.Key.Key_Down: -1}.get(Qt.Key(key))
            return partial(self._step_volume, steps) if steps else None
        if not plain:
            return None
        if key in (Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            # Lists, combo boxes and sliders page through their own content.
            if isinstance(focused, (QAbstractScrollArea, QComboBox, QAbstractSlider)):
                return None
            return partial(self._step_channel, -1 if key == Qt.Key.Key_PageUp else 1)
        if key == Qt.Key.Key_Space:
            return None if isinstance(focused, QAbstractButton) else self._on_play_button
        if key == Qt.Key.Key_M:
            return self._on_toggle_mute
        if key == Qt.Key.Key_F:
            return self._on_toggle_fullscreen
        if key == Qt.Key.Key_Backspace:
            return self._play_previous_channel
        return None

    def _focus_search(self) -> None:
        self.menu_bar.show_library_panel_action.setChecked(True)  # a hidden field takes no typing
        self.left_panel.focus_search()

    def _focus_channel_list(self) -> None:
        self.left_panel.search_bar.flush()
        view = self.left_panel.channel_list
        if view.channel_model.rowCount():
            if view.highlighted_channel() is None:
                view.select_row(0)
            view.setFocus()

    def _step_volume(self, steps: int) -> None:
        slider = self.right_panel.volume_slider
        if slider.isEnabled():  # disabled while muted and during a load
            slider.setValue(slider.value() + steps * _VOLUME_STEP)

    def _step_channel(self, delta: int) -> None:
        """Play the next or previous channel of the open list; nothing happens past either end."""
        view = self.left_panel.current_list()
        highlighted = view.highlighted_channel()
        key = highlighted.identity_key() if highlighted else None
        # The last target stays the starting point even when it could not be played.
        anchor = key if key and key == self._zap_key else self._current_channel_key()
        if view is self.left_panel.recent_list:
            # Playing moves a channel to the top of Recent, so keep the order zapping began with.
            self._recent_walk = self._recent_walk or view.channel_model.channels()
            channels = self._recent_walk
            row = next((i for i, c in enumerate(channels) if c.identity_key() == anchor), -1)
        else:
            self._recent_walk = []  # zapping elsewhere ends the walk: the next one starts anew
            channels = view.channel_model.channels()
            # The highlighted row itself when it is the starting point: an address can be listed twice.
            on_it = key and key == anchor
            row = view.currentIndex().row() if on_it else view.channel_model.row_for_channel_key(anchor)
        if row >= 0:
            row += delta
        else:
            row = view.currentIndex().row() if highlighted else 0
        if not 0 <= row < len(channels):
            return
        channel = channels[row]
        self._zap_key = channel.identity_key()
        if view is self.left_panel.recent_list:
            view.select_channel_key(self._zap_key)
        else:
            view.select_row(row)
        self._on_channel_selected(channel)

    def _play_previous_channel(self) -> None:
        previous = self._previous_channel
        if previous is None:  # nothing to go back to since the start: ask the history
            current = self._current_channel_key()
            previous = next((c for c in self._recent(2) if c.identity_key() != current), None)
        if previous is None:
            self.show_notification("No previous channel yet. Play another channel first.", NotificationType.INFO)
            return
        self._on_channel_selected(previous)

    def closeEvent(self, event) -> None:
        self._now_next_timer.stop()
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
        # The fallback size is the one the window returns to, not the maximized one.
        size = self.normalGeometry().size() if self.isMaximized() or self.isFullScreen() else self.size()
        snapshot: dict[str, object] = {
            "theme": self._theme,
            "window_width": size.width(),
            "window_height": size.height(),
            "window_geometry": self.saveGeometry().toBase64().data().decode("ascii"),
            "is_muted": is_muted,
            "active_tab_index": self.left_panel.tabs.currentIndex(),
            "search_text": self.left_panel.search_bar.text(),
            "left_panel_visible": self.left_panel.isVisible(),
        }
        if self._current_playlist():  # without one the combo only offers "All"
            snapshot["selected_category"] = self._selected_category()
        sizes = tuple(self.splitter.sizes())
        if all(sizes):  # a hidden panel reports 0; keep the last usable split
            snapshot["splitter_sizes"] = sizes
        return snapshot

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
        # Menu shortcuts work even though the overlay covers the window.
        for action in (
            self.menu_bar.playlist_manager_action,
            self.menu_bar.load_epg_file_action,
            self.menu_bar.refresh_epg_action,
        ):
            action.setEnabled(enabled)

    def _on_loading_cancel_requested(self) -> None:
        if self._load is not None and self._load.rendering:
            # The source is already on screen: only the wait is left to end.
            self._clear_pending_channel()
            self._on_playlist_render_complete()
        self.playlist_controller.cancel_by_user()
        self.epg_controller.cancel_loading(emit_signal=True)

    def _on_playlist_render_progress(self, loaded_count: int, total_count: int) -> None:
        self.loading_overlay.update_detail(f"Rendering channel list ({loaded_count:,} / {total_count:,})")
        self._set_status_chip(
            self.playlist_status_label,
            f"Rendering {loaded_count:,}/{total_count:,}",
            "warning",
        )

    def _on_playlist_render_complete(self) -> None:
        if self._load is None or not self._load.rendering:
            return  # a newer load has taken over
        playlist = self._current_playlist()
        if playlist is None:
            self._end_load()
            return

        try:
            self._persist_playlist_state(playlist)
            self._refresh_favorites(refresh_channels=False)
            self._refresh_recent_channels()
            self._restore_pending_channel(playlist)
        except RepositoryError as exc:
            logger.warning("Could not finish loading the playlist: %s", exc)
            self._show_error(
                "The channels are loaded, but your saved data could not be updated. "
                "Check free disk space, then load the source again."
            )
        finally:
            self._end_load()  # whatever happened, the window must become usable again
        self._show_playlist_chip(playlist)
        if self._current_channel:
            self._update_epg(self._current_channel.epg_id)
        if not self.epg_controller.is_loading:
            self._update_epg_status_label()

        warning_count = len(playlist.parse_warnings)
        if warning_count:
            self.show_notification(
                f"Loaded {len(playlist.channels)} channels with {warning_count} warnings",
                NotificationType.WARNING,
            )
        else:
            self.show_notification(f"Loaded {len(playlist.channels)} channels", NotificationType.SUCCESS)
        self._auto_load_provider_guide()
