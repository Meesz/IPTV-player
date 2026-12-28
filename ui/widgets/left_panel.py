from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from core.models import Channel, Program
from core.redaction import redact_url
from ui.widgets.channel_list_view import ChannelListView
from ui.widgets.logo_provider import ChannelLogoProvider
from ui.widgets.search_bar import SearchBar
from ui.widgets.searchable_combo_box import SearchableComboBox, WheelSafeComboBox

SORT_OPTIONS = [
    ("A-Z", "name_asc"),
    ("Z-A", "name_desc"),
    ("Group", "group"),
    ("Favorites First", "favorites_first"),
]

_MIN_WIDTH = 340
_MAX_MIN_WIDTH = 420

_OPEN_MANAGER_LABEL = "Open Playlist Manager"
_CLEAR_FILTERS_LABEL = "Clear filters"
_EMPTY_CHANNELS_TITLE = "No channels match"
_EMPTY_CHANNELS_DETAIL = "Adjust the category or search filters to broaden the results."
_EMPTY_FAVORITES_TITLE = "No favorite channels"
_EMPTY_FAVORITES_DETAIL = "Use the Favorite control while watching a channel to pin it here."
_EMPTY_RECENT_TITLE = "Nothing played recently"
_EMPTY_RECENT_DETAIL = "Recently watched channels will appear here after playback starts."


def _unsaved_source(identity: str) -> str:
    """What to call a source that is not in the library, without the secrets its address may hold."""
    kind, separator, rest = identity.partition("::")
    if kind == "file":
        return Path(rest).name
    if kind == "xtream":
        return redact_url(rest.split("::", 1)[0])  # the server only; the user name is private
    return redact_url(rest if separator else identity) or "active"


class CollectionStateWidget(QFrame):
    """Calm, centred empty/loading state with an optional action button."""

    action_requested = pyqtSignal()

    def __init__(self, title: str, detail: str, action_label: str = ""):
        super().__init__()
        self.setObjectName("collection_state")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.setSpacing(8)
        layout.addStretch(1)

        self.title_label = QLabel(title)
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setObjectName("state_title")
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)

        self.detail_label = QLabel(detail)
        self.detail_label.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_label.setObjectName("state_detail")
        self.detail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.detail_label.setWordWrap(True)
        layout.addWidget(self.detail_label)

        self.action_button = QPushButton()
        self.action_button.setProperty("accent", True)
        self.action_button.clicked.connect(self.action_requested)
        layout.addSpacing(4)
        layout.addWidget(self.action_button, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addStretch(2)
        self._set_action(action_label)

    def _set_action(self, action_label: str) -> None:
        self.action_button.setText(action_label)
        self.action_button.setVisible(bool(action_label))

    def set_content(self, title: str, detail: str, action_label: str = "") -> None:
        self.title_label.setText(title)
        self.detail_label.setText(detail)
        self._set_action(action_label)


class LeftPanel(QFrame):
    """Guide panel: channel/favorite/recent collections with search and filters."""

    manage_sources_requested = pyqtSignal()
    clear_filters_requested = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.setObjectName("library_panel")
        self.setFrameStyle(QFrame.Shape.NoFrame)
        self.setMinimumWidth(_MIN_WIDTH)
        self._logo_provider = ChannelLogoProvider(self)
        self._collection_views: dict[QWidget, tuple[QStackedWidget, CollectionStateWidget]] = {}
        self._channel_program_resolver: Callable[[list[Channel]], dict[str, Program]] | None = None
        self._channel_program_timer = QTimer(self)
        self._channel_program_timer.setSingleShot(True)
        self._channel_program_timer.timeout.connect(self._refresh_visible_channel_programs)
        self._init_ui()

    def _init_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)

        self.tabs = QTabWidget()
        tab_bar = self.tabs.tabBar()
        assert tab_bar is not None  # QTabWidget always creates its tab bar
        tab_bar.setExpanding(True)
        tab_bar.setUsesScrollButtons(False)
        tab_bar.setElideMode(Qt.TextElideMode.ElideRight)
        tab_bar.setDrawBase(False)
        self.channel_list = ChannelListView(self._logo_provider)
        self.channel_list.visible_channels_changed.connect(self._schedule_visible_program_refresh)
        self.favorites_list = ChannelListView(self._logo_provider)
        self.recent_list = ChannelListView(self._logo_provider)
        self.channel_list.setAccessibleName("Channels")
        self.favorites_list.setAccessibleName("Favorite channels")
        self.recent_list.setAccessibleName("Recent channels")
        self.favorites_list.visible_channels_changed.connect(self._schedule_visible_program_refresh)
        self.recent_list.visible_channels_changed.connect(self._schedule_visible_program_refresh)

        self.tabs.addTab(self._build_channels_page(), "Channels")
        self.tabs.addTab(
            self._wrap_collection(self.favorites_list, _EMPTY_FAVORITES_TITLE, _EMPTY_FAVORITES_DETAIL),
            "Favorites",
        )
        self.tabs.addTab(
            self._wrap_collection(self.recent_list, _EMPTY_RECENT_TITLE, _EMPTY_RECENT_DETAIL),
            "Recent",
        )
        layout.addWidget(self.tabs, stretch=1)

    def _build_channels_page(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 4, 0, 0)
        layout.setSpacing(8)

        self.search_bar = SearchBar()
        layout.addWidget(self.search_bar)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)

        self.category_combo = SearchableComboBox(
            search_placeholder="Search categories",
            empty_text="No matching categories",
            pinned_texts=("All",),
        )
        self.category_combo.setPlaceholderText("Category")
        self.category_combo.setAccessibleName("Category")
        self.category_combo.popup_list.setAccessibleName("Categories")
        controls.addWidget(self.category_combo, stretch=2)

        self.sort_combo = WheelSafeComboBox()
        for label, value in SORT_OPTIONS:
            self.sort_combo.addItem(label, value)
        self.sort_combo.setAccessibleName("Sort channels")
        controls.addWidget(self.sort_combo, stretch=1)
        layout.addLayout(controls)

        self.search_current_group_checkbox = QCheckBox("Search within category")
        self.search_current_group_checkbox.setChecked(True)
        # The count shares the checkbox's row, so showing or changing it moves nothing.
        filter_row = QHBoxLayout()
        filter_row.addWidget(self.search_current_group_checkbox)
        filter_row.addStretch(1)
        self.count_label = QLabel()
        self.count_label.setTextFormat(Qt.TextFormat.PlainText)
        self.count_label.setObjectName("state_detail")
        self.count_label.setAccessibleName("Channel count")
        filter_row.addWidget(self.count_label)
        layout.addLayout(filter_row)

        layout.addWidget(
            self._wrap_collection(
                self.channel_list,
                "No playlist loaded",
                "Load a playlist to browse channels.",
                action_label=_OPEN_MANAGER_LABEL,
            ),
            stretch=1,
        )
        return page

    def _wrap_collection(
        self,
        widget: QWidget,
        title: str,
        detail: str,
        *,
        action_label: str = "",
    ) -> QWidget:
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)

        stacked = QStackedWidget()
        state = CollectionStateWidget(title, detail, action_label)
        state.action_requested.connect(lambda: self._on_state_action(state))
        stacked.addWidget(widget)
        stacked.addWidget(state)
        layout.addWidget(stacked)
        self._collection_views[widget] = (stacked, state)
        stacked.setCurrentWidget(state)
        return container

    def _on_state_action(self, state: CollectionStateWidget) -> None:
        if state.action_button.text() == _CLEAR_FILTERS_LABEL:
            self.clear_filters_requested.emit()
        else:
            self.manage_sources_requested.emit()

    def _set_count(self, total: int | None) -> None:
        text = "" if total is None else f"{total:,} channel{'' if total == 1 else 's'}"
        self.count_label.setText(text)
        self.count_label.setAccessibleName(text or "Channel count")

    def current_list(self) -> ChannelListView:
        """The list of the open tab."""
        return (self.channel_list, self.favorites_list, self.recent_list)[self.tabs.currentIndex()]

    def focus_search(self) -> None:
        self.tabs.setCurrentIndex(0)
        self.search_bar.setFocus()

    def add_channels(
        self,
        channels: list[Channel],
        *,
        current_programs: dict[str, Program] | None = None,
        show_now_playing: bool = True,
        favorites: set[tuple[str, str]] | None = None,
        current_channel_key: tuple[str, str] | None = None,
    ) -> None:
        self.set_channel_results(
            channels,
            current_programs=current_programs,
            show_now_playing=show_now_playing,
            favorites=favorites,
            current_channel_key=current_channel_key,
            empty_title=_EMPTY_CHANNELS_TITLE,
            empty_detail=_EMPTY_CHANNELS_DETAIL,
        )

    def set_channel_results(  # noqa: PLR0913  (keyword-only options of one refill)
        self,
        channels: list[Channel],
        *,
        current_programs: dict[str, Program] | None = None,
        current_program_resolver: Callable[[list[Channel]], dict[str, Program]] | None = None,
        show_now_playing: bool = True,
        favorites: set[tuple[str, str]] | None = None,
        current_channel_key: tuple[str, str] | None = None,
        empty_title: str = _EMPTY_CHANNELS_TITLE,
        empty_detail: str = _EMPTY_CHANNELS_DETAIL,
        progress_callback: Callable[[int, int], None] | None = None,
        completion_callback: Callable[[], None] | None = None,
        reveal_current: bool = False,
        keep_scroll: bool = False,
    ) -> None:
        self.cancel_channel_population()
        favorites = favorites or set()
        current_programs = current_programs or {}
        total = len(channels)
        self._set_count(total)

        if total == 0:
            self.channel_list.clear_channels()
            filtered = self.search_bar.text().strip() or self.category_combo.currentIndex() > 0
            self._set_collection_state(
                self.channel_list, empty_title, empty_detail, _CLEAR_FILTERS_LABEL if filtered else ""
            )
            if progress_callback:
                progress_callback(0, 0)
            if completion_callback:
                completion_callback()
            return

        self._show_collection(self.channel_list)
        self._channel_program_resolver = current_program_resolver if show_now_playing else None
        self.channel_list.set_channels(
            channels,
            favorite_keys=favorites,
            current_channel_key=current_channel_key,
            show_now_playing=show_now_playing,
            keep_scroll=keep_scroll,
        )
        self.channel_list.update_current_programs(current_programs)
        if reveal_current:
            self.channel_list.select_channel_key(current_channel_key)
        self._schedule_visible_program_refresh()
        if progress_callback:
            progress_callback(total, total)
        if completion_callback:
            QTimer.singleShot(0, completion_callback)

    def cancel_channel_population(self) -> None:
        self._channel_program_resolver = None
        self._channel_program_timer.stop()
        self.channel_list.cancel_pending_updates()

    def add_favorites(
        self,
        channels: list[Channel],
        *,
        current_programs: dict[str, Program] | None = None,
        show_now_playing: bool = True,
        current_channel_key: tuple[str, str] | None = None,
        source_names: Mapping[str, str] | None = None,
    ) -> None:
        names = source_names or {}
        meta_suffixes = {
            i: f"Source {names.get(ch.playlist_path) or _unsaved_source(ch.playlist_path)}"
            for i, ch in enumerate(channels)
        }
        self.favorites_list.channel_model.sync_channels(
            channels,
            favorite_keys={channel.identity_key() for channel in channels},
            current_channel_key=current_channel_key,
            show_now_playing=show_now_playing,
            meta_suffixes=meta_suffixes,
        )
        if not channels:
            self._set_collection_state(self.favorites_list, _EMPTY_FAVORITES_TITLE, _EMPTY_FAVORITES_DETAIL)
            return

        self._show_collection(self.favorites_list)
        self.favorites_list.update_current_programs(current_programs or {})

    def add_recent_channels(
        self,
        channels: list[Channel],
        *,
        current_programs: dict[str, Program] | None = None,
        show_now_playing: bool = True,
        favorites: set[tuple[str, str]] | None = None,
        current_channel_key: tuple[str, str] | None = None,
    ) -> None:
        meta_suffixes: dict[int, str] = {}
        for i, ch in enumerate(channels):
            if ch.last_played_at:
                played_at = datetime.fromtimestamp(ch.last_played_at).strftime("%Y-%m-%d %H:%M")
                meta_suffixes[i] = f"Last played {played_at}"
        self.recent_list.channel_model.sync_channels(
            channels,
            favorite_keys=favorites or set(),
            current_channel_key=current_channel_key,
            show_now_playing=show_now_playing,
            meta_suffixes=meta_suffixes,
        )
        if not channels:
            self._set_collection_state(self.recent_list, _EMPTY_RECENT_TITLE, _EMPTY_RECENT_DETAIL)
            return

        self._show_collection(self.recent_list)
        self.recent_list.update_current_programs(current_programs or {})

    def show_loading_state(self, target: str, title: str, detail: str, *, action_label: str = "") -> None:
        widget = self._widget_for_target(target)
        if widget is self.channel_list:
            self._set_count(None)
        self._set_collection_state(widget, title, detail, action_label)

    def set_sort_mode(self, mode: str) -> None:
        index = self.sort_combo.findData(mode)
        if index >= 0:
            self.sort_combo.setCurrentIndex(index)

    def set_theme_mode(self, mode: str, font_scale: float = 1.0) -> None:
        # Wider for larger text, but never so wide that the player loses its room at the minimum size.
        self.setMinimumWidth(min(round(_MIN_WIDTH * font_scale), _MAX_MIN_WIDTH))
        for view in (self.channel_list, self.favorites_list, self.recent_list):
            view.set_theme_mode(mode, font_scale)

    def highlight_channel(self, channel: Channel) -> None:
        self.set_current_channel(channel.identity_key())
        for view in (self.channel_list, self.favorites_list, self.recent_list):
            view.select_channel_key(channel.identity_key())

    def set_current_channel(self, channel_key: tuple[str, str] | None) -> None:
        """Move the PLAYING badge in all three lists."""
        for view in (self.channel_list, self.favorites_list, self.recent_list):
            view.channel_model.set_current_channel_key(channel_key)

    def set_favorite_keys(self, favorite_keys: set[tuple[str, str]]) -> None:
        for view in (self.channel_list, self.favorites_list, self.recent_list):
            view.channel_model.set_favorite_keys(favorite_keys)

    def update_guide(self, resolver: Callable[[list[Channel]], dict[str, Program]], show_now_playing: bool) -> None:
        """Show a new guide, or show or hide programmes, without refilling the lists."""
        self._channel_program_resolver = resolver if show_now_playing else None
        for view in (self.channel_list, self.favorites_list, self.recent_list):
            view.channel_model.reset_programs(show_now_playing)
        # The channel list can be huge, so only what is on screen is looked up.
        self.channel_list.refresh_visible_programs(resolver)
        for view in (self.favorites_list, self.recent_list):
            view.update_current_programs(resolver(view.channel_model.channels()))

    def _widget_for_target(self, target: str) -> QWidget:
        mapping = {
            "channels": self.channel_list,
            "favorites": self.favorites_list,
            "recent": self.recent_list,
        }
        return mapping[target]

    def _set_collection_state(self, widget: QWidget, title: str, detail: str, action_label: str = "") -> None:
        stacked, state = self._collection_views[widget]
        state.set_content(title, detail, action_label)
        stacked.setCurrentWidget(state)

    def _show_collection(self, widget: QWidget) -> None:
        stacked, _ = self._collection_views[widget]
        stacked.setCurrentWidget(widget)

    def _schedule_visible_program_refresh(self) -> None:
        if self._channel_program_resolver is None:
            return
        self._channel_program_timer.start(75)

    def _refresh_visible_channel_programs(self) -> None:
        if self._channel_program_resolver is not None:
            self.refresh_visible_programs(self._channel_program_resolver)

    def refresh_visible_programs(self, resolver: Callable[[list[Channel]], dict[str, Program]]) -> None:
        """Bring the rows on screen up to date; ended programmes disappear. Other tabs catch up when opened."""
        views = (self.channel_list, self.favorites_list, self.recent_list)  # in tab order
        views[self.tabs.currentIndex()].refresh_visible_programs(resolver)
